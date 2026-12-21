"""Watches whether certificates come round, and warns via ntfy when one hangs.

A stopgap in the same shape as ``capacity_watcher.py``: the cert-manager controller on ODCN
is not ours, so its metrics are not in RIG's own Prometheus and ntfy from OPI is the one
route that demonstrably arrives. OPI reads the Certificates and Challenges of its own tenant
namespaces over the Capsule Proxy.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from opi.connectors.kubectl import KubectlConnectionError, KubectlConnector, KubectlExecutionError
from opi.connectors.ntfy import notify
from opi.core.config import settings
from opi.services.argocd_operation import seconds_since

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 300
STUCK_SECONDS = 15 * 60

CERTIFICATE_TYPE = "certificates.cert-manager.io"
CHALLENGE_TYPE = "challenges.acme.cert-manager.io"


class CertificateReadError(Exception):
    """The Certificates or Challenges could not be read, so nothing is known about them."""


@dataclass(frozen=True)
class StuckCertificate:
    """One Certificate or Challenge that has not been healthy for too long."""

    namespace: str
    kind: str
    name: str
    dns_names: str
    reason: str

    @property
    def key(self) -> str:
        return f"{self.namespace}/{self.kind}/{self.name}"

    def line(self) -> str:
        host = f" ({self.dns_names})" if self.dns_names else ""
        return f"{self.kind} {self.namespace}/{self.name}{host}: {self.reason}"


def _ready_condition(certificate: dict[str, Any]) -> dict[str, Any] | None:
    conditions = (certificate.get("status") or {}).get("conditions") or []
    return next((c for c in conditions if c.get("type") == "Ready"), None)


def _reason(condition: dict[str, Any] | None) -> str:
    if condition is None:
        return "nog geen status"
    parts = [str(p) for p in (condition.get("reason"), condition.get("message")) if p]
    return ": ".join(parts) if parts else "niet Ready"


def _stuck_for_too_long(timestamp: str | None, now: datetime) -> bool:
    age = seconds_since(timestamp, now=now)
    return age is not None and age > STUCK_SECONDS


def evaluate_certificates(
    certificates: list[dict[str, Any]], challenges: list[dict[str, Any]], now: datetime
) -> list[StuckCertificate]:
    """The Certificates not Ready and the Challenges not valid for longer than the threshold."""
    stuck: list[StuckCertificate] = []

    for certificate in certificates:
        condition = _ready_condition(certificate)
        if condition is not None and condition.get("status") == "True":
            continue
        metadata = certificate.get("metadata") or {}
        since = (condition or {}).get("lastTransitionTime") or metadata.get("creationTimestamp")
        if not _stuck_for_too_long(since, now):
            continue
        stuck.append(
            StuckCertificate(
                namespace=metadata.get("namespace", ""),
                kind="Certificate",
                name=metadata.get("name", ""),
                dns_names=", ".join(str(n) for n in (certificate.get("spec") or {}).get("dnsNames") or []),
                reason=_reason(condition),
            )
        )

    for challenge in challenges:
        status = challenge.get("status") or {}
        if status.get("state") == "valid":
            continue
        metadata = challenge.get("metadata") or {}
        if not _stuck_for_too_long(metadata.get("creationTimestamp"), now):
            continue
        state = str(status.get("state") or "nog geen status")
        message = str(status.get("reason") or "")
        stuck.append(
            StuckCertificate(
                namespace=metadata.get("namespace", ""),
                kind="Challenge",
                name=metadata.get("name", ""),
                dns_names=str((challenge.get("spec") or {}).get("dnsName") or ""),
                reason=f"{state}: {message}" if message else state,
            )
        )

    return stuck


class CertificateWatcher:
    """Every five minutes: read Certificates and Challenges, notify on a new stuck one."""

    def __init__(self) -> None:
        self._running = False
        self._task: asyncio.Task | None = None
        # One notice per object per incident, not one per tick; coming back healthy re-arms it.
        self._alerted: set[str] = set()
        # "We could not look" must not read as "nothing is wrong", and not as a push per tick either.
        self._read_failure_reported = False

    async def start(self) -> None:
        self._running = True
        self._task = asyncio.create_task(self._run())
        logger.info(
            "Certificate watcher started (every %ds, alert after %ds not ready)", INTERVAL_SECONDS, STUCK_SECONDS
        )

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        logger.info("Certificate watcher stopped")

    async def _run(self) -> None:
        while self._running:
            try:
                await self.tick()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Error in certificate watcher")
            try:
                await asyncio.sleep(INTERVAL_SECONDS)
            except asyncio.CancelledError:
                break

    async def tick(self) -> None:
        """One round: read, evaluate, and send what is new."""
        try:
            certificates = await self._list(CERTIFICATE_TYPE)
            challenges = await self._list(CHALLENGE_TYPE)
        except CertificateReadError as error:
            logger.warning("Certificate watcher could not read the certificates: %s", error)
            await self._report_read_failure()
            return
        self._read_failure_reported = False

        stuck = evaluate_certificates(certificates, challenges, datetime.now(UTC))
        logger.info(
            "Certificate watch: %d certificate(s), %d challenge(s), %d not in order",
            len(certificates),
            len(challenges),
            len(stuck),
        )

        keys = {item.key for item in stuck}
        self._alerted &= keys
        new = [item for item in stuck if item.key not in self._alerted]
        if not new:
            return
        self._alerted |= {item.key for item in new}
        await self._send(
            f"ZAD {settings.CLUSTER_MANAGER}: certificaat komt niet rond",
            "\n".join(item.line() for item in new),
        )

    async def _report_read_failure(self) -> None:
        if self._read_failure_reported:
            return
        self._read_failure_reported = True
        await self._send(
            f"ZAD {settings.CLUSTER_MANAGER}: kan certificaten niet lezen",
            "OPI kan de Certificates of Challenges niet opvragen, dus een vastgelopen certificaat valt nu "
            "niet op. Kijk op de leesrechten via Capsule en op de log van de operations-manager.",
        )

    async def _list(self, resource_type: str) -> list[dict[str, Any]]:
        """The items of one resource type in every namespace OPI may see."""
        kubectl = KubectlConnector()
        if not KubectlConnector.is_connected:
            raise CertificateReadError("kubectl is niet verbonden")
        try:
            stdout, stderr, code = await kubectl.run_command(["get", resource_type, "--all-namespaces", "-o", "json"])
        except (OSError, KubectlConnectionError, KubectlExecutionError) as error:
            raise CertificateReadError(f"{resource_type} niet op te vragen: {error}") from error
        if code != 0:
            raise CertificateReadError(f"{resource_type} niet op te vragen: kubectl gaf {code}: {stderr.strip()}")
        try:
            return json.loads(stdout).get("items") or []
        except (json.JSONDecodeError, AttributeError) as error:
            raise CertificateReadError(f"{resource_type} niet te lezen: {error}") from error

    async def _send(self, title: str, body: str) -> None:
        # notify is synchronous (httpx), the same as in the other watchers.
        await asyncio.to_thread(notify, title, body, "high", "lock")
