"""Read and write ``deployments[].shutdown``: the deliberate off-switch of a deployment.

One block, one meaning: is it there, the deployment is off and stays off until somebody
turns it on. Deliberately separate from ``disabled`` (automatic, per component, cleared by
the next rollout) and from ``sleep`` (comes back by itself on the first visit), because a
deployment switched off for a security reason must not come back on an image update.

Everything that renders, wakes, sweeps or starts a job asks ``is_shut_down`` here; nobody
reads the block itself.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from opi.services.project import Project

logger = logging.getLogger(__name__)

#: The ``deployments[]`` key this state lives under.
#:
#: Deliberately NOT declared in ``deployment_runtime_keys``: a clone (the PR preview of a
#: deployment that is off for a security reason) must inherit the switch, or that preview
#: puts the very code back online. This is where it differs from ``sleep``.
DEPLOYMENT_KEY = "shutdown"

#: Upper bound on the reason, matching the JSON schema. A reason is a sentence, not a
#: document, and it is rendered on the deployment page.
MAX_REASON_LENGTH = 500


class ShutdownReasonError(ValueError):
    """The reason given for switching a deployment off is missing or too long."""


@dataclass(frozen=True)
class ShutdownState:
    """A deployment's shutdown record as stored under ``deployments[].shutdown``."""

    reason: str
    by: str = ""
    at: str | None = None


def validate_reason(reason: str | None) -> str:
    """The reason, stripped, or a ``ShutdownReasonError`` saying what is wrong with it.

    The one definition of the rule: the web route, the v2 route and the schema all hold a
    reason to the same bound.
    """
    text = (reason or "").strip()
    if not text:
        raise ShutdownReasonError("Geef een reden op waarom deze deployment uit gaat.")
    if len(text) > MAX_REASON_LENGTH:
        raise ShutdownReasonError(f"De reden mag maximaal {MAX_REASON_LENGTH} tekens lang zijn.")
    return text


def read(project_data: dict[str, Any], deployment_name: str) -> ShutdownState | None:
    """The deployment's shutdown record, or None when it is switched on."""
    deployment = Project(project_data).find("deployments", name=deployment_name)
    block = (deployment or {}).get(DEPLOYMENT_KEY)
    if not isinstance(block, dict):
        return None
    return ShutdownState(reason=str(block.get("reason", "")), by=str(block.get("by", "")), at=block.get("at"))


def is_shut_down(project_data: dict[str, Any], deployment_name: str) -> bool:
    """Whether this deployment is switched off. The one guard every caller asks."""
    return read(project_data, deployment_name) is not None


def shut_down(project_data: dict[str, Any], deployment_name: str, reason: str, by: str) -> bool:
    """Switch the deployment off in place; False when it was already off or is unknown.

    ``by`` and ``at`` are the server's: who asked and when, never a value from the caller.
    """
    deployment = Project(project_data).find("deployments", name=deployment_name)
    if deployment is None:
        logger.warning(f"Deployment '{deployment_name}' not found for a shutdown")
        return False
    if DEPLOYMENT_KEY in deployment:
        return False
    deployment[DEPLOYMENT_KEY] = {
        "reason": validate_reason(reason),
        "by": by,
        "at": datetime.now(UTC).isoformat(),
    }
    return True


def start(project_data: dict[str, Any], deployment_name: str) -> bool:
    """Switch the deployment back on in place; False when it was already on or is unknown."""
    deployment = Project(project_data).find("deployments", name=deployment_name)
    if deployment is None:
        logger.warning(f"Deployment '{deployment_name}' not found for a start")
        return False
    return deployment.pop(DEPLOYMENT_KEY, None) is not None
