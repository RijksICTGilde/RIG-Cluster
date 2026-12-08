"""Generic startup runner: let every service install its platform side (RC-556).

A service that needs something on the cluster itself, outside any project, had nowhere to
say so: the vault created its Keycloak clients and the Secret of its authorization wall
from the project path, so the vault stood half installed until somebody happened to
process a project that used it.

This module fires ``ActionEvent.PLATFORM_STARTUP`` instead, once per boot, for the cluster
this OPI manages and only for the services that cluster can deliver. The startup never
names a service, and it never waits on one: the run lives in a background task, each
listener retries on its own with backoff, and a failure is logged rather than raised.
"""

from __future__ import annotations

import logging

from opi.core.connect_retry import retry_on_connect_error
from opi.services.catalog.base import PlatformStartupContext, Service
from opi.services.registry import listeners
from opi.services.services_enums import ActionEvent

logger = logging.getLogger(__name__)

#: How long one service may keep retrying. Long enough to ride out a Keycloak or a vault
#: that is still coming up on a fresh rollout, bounded so a misconfiguration ends in one
#: error instead of a line every minute forever.
RETRY_BUDGET_SECONDS = 1800


async def run_platform_startup_hooks(cluster: str) -> list[str]:
    """Let every listening service install what it needs on ``cluster``.

    Returns one line per thing a service reports it arranged. A service the cluster cannot
    deliver is skipped; a service that keeps failing is logged and the next one still runs.
    """
    ctx = PlatformStartupContext(cluster=cluster)
    notices: list[str] = []
    for service in listeners(ActionEvent.PLATFORM_STARTUP):
        if not service.available_on_cluster(cluster):
            logger.info("Platform setup skipped for %s: not available on %s", service.service_type.value, cluster)
            continue
        notices.extend(await _run_with_retry(service, ctx))
    return notices


async def _run_with_retry(service: Service, ctx: PlatformStartupContext) -> list[str]:
    """One service's handlers, retried while they fail, and never raising.

    Every failure is retried, not only a connect error: a Keycloak that is up but has no
    realm yet and a vault that is still sealed both answer, and reading either as "nothing
    to do here" is how this silently stayed half installed.
    """
    description = f"platform setup of {service.service_type.value}"
    try:
        notices = await retry_on_connect_error(
            lambda: service.handle_action(ActionEvent.PLATFORM_STARTUP, ctx),
            budget_seconds=RETRY_BUDGET_SECONDS,
            description=description,
            retry_on=lambda _error: True,
        )
    except Exception as error:  # noqa: BLE001  # the boot must survive a service that cannot be set up
        logger.error("Platform setup of %s did not succeed: %s", service.service_type.value, error)
        return []
    for notice in notices:
        logger.info("Platform setup of %s: %s", service.service_type.value, notice)
    return notices
