"""deployment-shutdown service package: switching one deployment off on purpose.

A system service (``kind=SYSTEM``): never in a project's services list, not selectable,
available on every deployment. It owns ``deployments[].shutdown`` and everything around
it: the state (``state.py``), the transitions (``flow.py``), the task handler
(``task.py``), the pod in front of a switched-off hostname (``manifests.py``), the buttons
(``actions.py``) and the web routes behind them (``web.py``).

It exists next to sleep-mode and deployment-health because it answers a third question.
Sleep-mode parks a deployment that comes back by itself; ``disabled`` is the platform's
automatic judgement about one broken component, cleared by the next rollout. This is a
deliberate decision about a whole deployment, and nothing lifts it but somebody switching
the deployment back on.
"""

from __future__ import annotations

from typing import Any

from opi.services.catalog.base import DeploymentStateContext, DeploymentStateFact, Service
from opi.services.catalog.deployment_shutdown.state import read
from opi.services.catalog.events import on
from opi.services.services import ServiceDefinition
from opi.services.services_enums import ServiceKind, ServiceType, UIEvent


class DeploymentShutdownService(Service):
    service_type = ServiceType.DEPLOYMENT_SHUTDOWN
    definition = ServiceDefinition(
        name="Deployment uitzetten",
        description=(
            "Systeemdienst: zet een deployment bewust uit, bijvoorbeeld om "
            "security-redenen, en weer aan wanneer dat mag. De componenten gaan naar nul "
            "replicas en blijven daar tot iemand de deployment aanzet; databases, opslag "
            "en inloggegevens blijven bewaard. Draait altijd, is niet kiesbaar."
        ),
        help_template="deployment_shutdown/help.md",
        icon="power",
        color="hemelblauw",
        selectable_per_component=False,
        variables=[],
        kind=ServiceKind.SYSTEM,
        # actions_provider (the off/on toggle) is bound at the bottom of this module; see
        # the note there for why it cannot be declared here.
    )
    # May enrol itself: a system service is not a user choice, so there is no
    # project-level decision to make first.
    allows_implicit_project_selection = True

    def web_routers(self) -> list[Any]:
        from opi.services.catalog.deployment_shutdown.web import shutdown_web_router

        return [*super().web_routers(), shutdown_web_router]

    @on(UIEvent.DEPLOYMENT_STATE)
    def report_shutdown_state(self, ctx: DeploymentStateContext) -> list[DeploymentStateFact]:
        """Report that this deployment was switched off on purpose, and why.

        A fact, not a verdict, with the same asymmetry as the other two reporters: it
        explains ABSENT application pods and nothing else. A component that is off and
        also broken keeps reporting broken.

        The badge says "Uitgezet" and not "Uitgeschakeld" or "Slaapstand": all three mean
        zero replicas, and only this one stays that way until a person acts. Read from the
        project file, never from the cluster.
        """
        shutdown = read(ctx.project_data, ctx.deployment_name)
        if shutdown is None:
            return []
        summary = "Deze deployment is uitgezet en blijft uit tot iemand hem weer aanzet."
        if shutdown.reason:
            summary += f" Reden: {shutdown.reason}"
        return [
            DeploymentStateFact(
                service=self.service_type.value,
                summary=summary,
                expects_no_application_pods=True,
                badge="Uitgezet",
                details={"reason": shutdown.reason, "by": shutdown.by, "at": shutdown.at or ""},
            )
        ]


# Bind the off/on toggle onto the bound ServiceDefinition, as sleep-mode does: the buttons
# live in actions.py, which imports this package's state helpers, so it cannot be imported
# before the class exists.
from opi.services.catalog.deployment_shutdown.actions import (  # noqa: E402  # bound after the class, see above
    shutdown_actions,
)

DeploymentShutdownService.definition.actions_provider = shutdown_actions
