"""How many pods a component runs, and how Kubernetes replaces them.

One place for three derivations the manifest build and the save check have to agree on:
the replica count, the rollout strategy, and whether two services ask for incompatible
shapes. The inputs are the answers of ``Service.pod_shape`` plus the one operational
consequence the services report about a deployment
(``DeploymentState.expects_no_application_pods``), so neither caller names a service.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from opi.services.catalog.base import PodShapeAnswer, PodShapeContext
from opi.services.deployment_state import collect_deployment_state
from opi.services.project import Project
from opi.services.registry import pod_shaping_services

logger = logging.getLogger(__name__)

STRATEGY_ROLLING_UPDATE = "RollingUpdate"
STRATEGY_RECREATE = "Recreate"


@dataclass(frozen=True)
class PodShape:
    """The shape of one component's pods: how many, and how they are replaced."""

    replicas: int
    strategy: str

    @property
    def is_highly_available(self) -> bool:
        """Whether more than one pod is meant to run, so the manifest spreads them.

        The one condition behind the three fields that only exist above one replica: the
        topology spread, ``maxSurge``/``maxUnavailable``, and the PodDisruptionBudget. At
        one replica the manifest stays exactly as it was.
        """
        return self.replicas > 1


def pod_shape_answers(
    project_data: dict[str, Any], deployment: dict[str, Any], deployment_component: dict[str, Any]
) -> list[PodShapeAnswer]:
    """Every service's answer about one component's pods, in registry order."""
    ctx = PodShapeContext(
        project_data=project_data,
        deployment=deployment,
        deployment_component=deployment_component,
        component=Project(project_data).find("components", name=deployment_component.get("reference", "")) or {},
    )
    answers: list[PodShapeAnswer] = []
    for service in pod_shaping_services():
        answers.extend(service.pod_shape(ctx))
    return answers


def derive_pod_shape(
    project_data: dict[str, Any],
    deployment: dict[str, Any],
    deployment_component: dict[str, Any],
    *,
    disabled: bool,
) -> PodShape:
    """The shape of ``deployment_component``'s pods, as the manifests must render it.

    Zero replicas when the component itself is off (``disabled``) or when a service says
    this deployment's application pods are meant to be absent (sleeping, switched off);
    otherwise the highest minimum any service asks for, and at least one.

    A ``single_pod`` answer wins over a higher minimum. A minimum that does not yield gets
    a log with it: the conflict is refused at save time, and a project file that already
    holds one must not put two pods on a volume that can only be attached to one of them. A
    minimum that yields (``PodShapeAnswer.preferably``) is answered rather than overruled,
    so it stays silent.
    """
    deployment_name = deployment.get("name", "")
    answers = pod_shape_answers(project_data, deployment, deployment_component)
    single = next((answer for answer in answers if answer.single_pod_reason), None)
    minimum = max((answer.minimum or 1 for answer in answers), default=1)
    insisted = max((answer.minimum or 1 for answer in answers if not answer.yields_to_single_pod), default=1)

    # The strategy does not depend on the count: a component held at zero still has to be
    # replaced the way its volumes allow once it comes back.
    strategy = STRATEGY_RECREATE if single is not None else STRATEGY_ROLLING_UPDATE

    if single is not None and insisted > 1:
        logger.warning(
            "Component '%s' in deployment '%s' asks for %d instances, but %s tolerates no second pod "
            "(%s); rolling out with one",
            deployment_component.get("reference", ""),
            deployment_name,
            insisted,
            single.service,
            single.single_pod_reason,
        )

    if disabled or collect_deployment_state(project_data, deployment_name).expects_no_application_pods:
        return PodShape(replicas=0, strategy=strategy)
    return PodShape(replicas=1 if single is not None else max(minimum, 1), strategy=strategy)


def pod_shape_conflicts(project_data: dict[str, Any]) -> list[str]:
    """Components where one service asks for a second pod and another forbids it.

    One generic check for both directions: neither service names the other, so switching
    on high availability where a volume cannot follow, and adding such a volume where high
    availability is already on, are refused by the same rule with the same sentence.

    A minimum that yields (``PodShapeAnswer.preferably``) is not a conflict: it asked for
    every component that can, and one that cannot is an answer.
    """
    messages: list[str] = []
    for deployment in project_data.get("deployments", []) or []:
        if not isinstance(deployment, dict):
            continue
        for entry in deployment.get("components", []) or []:
            if not isinstance(entry, dict):
                continue
            answers = pod_shape_answers(project_data, deployment, entry)
            single = next((answer for answer in answers if answer.single_pod_reason), None)
            wants_more = next(
                (answer for answer in answers if (answer.minimum or 1) > 1 and not answer.yields_to_single_pod),
                None,
            )
            if single is None or wants_more is None:
                continue
            messages.append(
                f"component '{entry.get('reference')}' in deployment '{deployment.get('name')}': "
                f"{wants_more.service} vraagt {wants_more.minimum} instanties, maar "
                f"{single.service} verdraagt geen tweede pod: {single.single_pod_reason}"
            )
    return messages
