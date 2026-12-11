"""Restarting the pods of a deployment, without touching git or the project file.

A pod reads some of its input only at startup (the keys from the vault). Changes that
happen outside ZAD therefore need a restart, and this is the one place that performs it:
the portal's button calls it, and so does an incoming event (features/inkomende-events.md).

Nothing here commits, so a restart leaves no trace in the project file; the audit row is
the record, written by the route or by the runner of the event.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from opi.connectors.kubectl import KubectlConnectionError, KubectlConnector, create_kubectl_connector
from opi.core.cluster_config import get_prefixed_namespace
from opi.core.config import settings
from opi.services.project import Project
from opi.services.project_file_handler import create_project_file_handler
from opi.utils.naming import generate_unique_name

logger = logging.getLogger(__name__)


class DeploymentNotFoundError(Exception):
    """The deployment does not exist in this project file."""


class DeploymentOnOtherClusterError(Exception):
    """The deployment runs on a cluster that this instance does not manage."""


class RestartOutcome(StrEnum):
    """What happened to one component's Deployment."""

    RESTARTED = "restarted"
    #: Zero replicas, so there is nothing to roll. A sleeping or switched-off component is
    #: deliberately not woken by a restart.
    SLEEPING = "sleeping"
    #: The cluster answered NotFound, so the component was never rolled out or is on its
    #: way out. A read that merely failed is FAILED, never this.
    MISSING = "missing"
    FAILED = "failed"


@dataclass(frozen=True)
class ComponentRestart:
    """One component and what the restart did with it."""

    component: str
    outcome: RestartOutcome


@dataclass(frozen=True)
class RestartResult:
    """What a restart of one deployment did, per component."""

    deployment: str
    components: list[ComponentRestart]

    def named(self, outcome: RestartOutcome) -> list[str]:
        """The components with this outcome, in the order of the project file."""
        return [c.component for c in self.components if c.outcome == outcome]

    @property
    def nothing_restarted(self) -> bool:
        """Whether a component failed and none restarted, so the call achieved nothing."""
        return bool(self.named(RestartOutcome.FAILED)) and not self.named(RestartOutcome.RESTARTED)


async def _restart_component(
    connector: KubectlConnector, unique_name: str, namespace: str, status: dict[str, str] | None
) -> RestartOutcome:
    """Restart one Kubernetes Deployment, or say why it was not restarted.

    ``status`` is this Deployment out of the namespace read, or None when that read did not
    mention it. Absence there is no proof of absence, because the read answers with an
    empty list on any failure, so it is checked against the cluster.
    """
    if status is None:
        try:
            exists = await connector.resource_exists("deployment", unique_name, namespace)
        except KubectlConnectionError as unreachable:
            logger.error(
                f"Cluster unreachable while looking for deployment/{unique_name} in {namespace}: {unreachable}"
            )
            return RestartOutcome.FAILED
        if exists is False:
            return RestartOutcome.MISSING
        if exists is None:
            return RestartOutcome.FAILED
    elif status.get("replicas") == "0":
        return RestartOutcome.SLEEPING

    restarted = await connector.restart_deployment(unique_name, namespace)
    return RestartOutcome.RESTARTED if restarted else RestartOutcome.FAILED


async def restart_deployment(
    project_data: dict[str, Any],
    deployment_name: str,
    components: list[str] | None = None,
    *,
    cause: str,
) -> RestartResult:
    """Restart the Deployment of every component of ``deployment_name``.

    ``components`` narrows it to those references; without it every component of the
    deployment is restarted. ``cause`` says why, for the log.

    Raises ``DeploymentNotFoundError`` when the deployment is not in the project file,
    ``DeploymentOnOtherClusterError`` when it runs on a cluster this instance does not
    manage, and ``ValueError`` when ``components`` names something the deployment does not
    have or when the declared namespace is not the project's own.
    """
    project_name = str(project_data.get("name") or "")
    deployment = Project(project_data).find("deployments", name=deployment_name)
    if deployment is None:
        raise DeploymentNotFoundError(f"No deployment '{deployment_name}' in project '{project_name}'")

    cluster = str(deployment.get("cluster") or "")
    if cluster != settings.CLUSTER_MANAGER:
        raise DeploymentOnOtherClusterError(
            f"Deployment '{deployment_name}' runs on cluster '{cluster}', "
            f"and this operations-manager manages '{settings.CLUSTER_MANAGER}'"
        )

    references = [
        c["reference"] for c in deployment.get("components") or [] if isinstance(c, dict) and c.get("reference")
    ]
    if components is not None:
        unknown = sorted(set(components) - set(references))
        if unknown:
            raise ValueError(f"Deployment '{deployment_name}' has no component {', '.join(unknown)}")
        references = [ref for ref in references if ref in components]

    # Through the shared reader: the declared namespace is tenant input, and that one pins
    # it to the project name instead of letting a restart reach another project's namespace.
    declared = create_project_file_handler().extract_deployment_namespace(project_data, deployment_name)
    namespace = get_prefixed_namespace(cluster, str(declared or project_name))
    connector = create_kubectl_connector()
    # The replicas come from the cluster and not from the project file: that is what says
    # whether there is anything to roll, whatever put the component at zero.
    statuses = {
        status["name"]: status for status in await connector.get_deployment_status(namespace) if status.get("name")
    }

    outcomes: list[ComponentRestart] = []
    for reference in references:
        unique_name = generate_unique_name(deployment_name, reference)
        outcome = await _restart_component(connector, unique_name, namespace, statuses.get(unique_name))
        outcomes.append(ComponentRestart(reference, outcome))

    result = RestartResult(deployment_name, outcomes)
    logger.info(
        f"Restart of '{project_name}/{deployment_name}' ({cause}): "
        f"{len(result.named(RestartOutcome.RESTARTED))} restarted, "
        f"{len(result.named(RestartOutcome.SLEEPING))} sleeping, "
        f"{len(result.named(RestartOutcome.MISSING))} missing, "
        f"{len(result.named(RestartOutcome.FAILED))} failed"
    )
    return result
