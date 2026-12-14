"""sleep-mode service: scale idle preview deployments to zero, wake on request.

The package is self-contained: this module is the declaration hub (config model +
version), ``config.py`` owns the cluster-wide default and the project merge,
``state.py`` the per-deployment runtime state, and the remaining modules the token,
the state transitions, the waker manifests, the action button, the API router and the
sweeper. Only ``__init__.py`` is imported by the registry; the router and scheduler are
bound explicitly by ``server.py`` (they pull in FastAPI / managers, which the catalog
must stay free of).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from opi.services.catalog.base import (
    ConfigLayer,
    DeploymentStateContext,
    DeploymentStateFact,
    RedeployContext,
    Service,
)
from opi.services.catalog.events import on
from opi.services.catalog.sleep_mode.config_model import SleepModeConfig
from opi.services.services import ServiceDefinition, service_entry_name
from opi.services.services_enums import ActionEvent, ServiceType, UIEvent


class SleepModeService(Service):
    service_type = ServiceType.SLEEP_MODE
    definition = ServiceDefinition(
        name="Slaapstand",
        description=(
            "Zet bepaalde deployments, op basis van matching, na een deadline in slaapstand "
            "en wek ze op verzoek weer op. De deployment doet een koude start."
        ),
        help_template="sleep_mode/help.md",
        icon="klok",
        color="donkerblauw",
        selectable_per_component=False,
        # Selectable in the wizard with its own project-level config section
        # (SleepModeService.config_form_section). A cluster-wide default still
        # applies, and `match` scopes which deployments it affects.
        variables=[],
        # actions_provider (the wake button) is bound at the bottom of this module; see
        # the note there for why it cannot be declared here.
    )
    config_model = SleepModeConfig
    config_schema_version = "1.0"
    config_section_id = "sleep-mode-config"
    modal_flow_id = "modal-edit-sleep-mode-config"

    # sleep-mode owns its project-level config fields; the wizard/edit layer sources
    # this section from here. Forms building blocks are imported lazily so the catalog
    # stays forms-free at import time (avoids the forms -> registry -> catalog cycle).

    def _config_selected(self, project_data: dict[str, Any]) -> bool:
        """Section visibility: whether this project selected sleep-mode."""
        return self.service_type.value in [
            service_entry_name(entry) for entry in project_data.get("services", []) or []
        ]

    def config_api_fields(self, layer: ConfigLayer) -> list[str]:
        return self.config_model_field_names() if layer is ConfigLayer.PROJECT else []

    def config_editables(self, layer: ConfigLayer) -> list[Editable]:
        if layer is not ConfigLayer.PROJECT:
            return []
        from opi.services.catalog.sleep_mode.editables import SLEEP_MODE_EDITABLES

        return SLEEP_MODE_EDITABLES

    def deployment_runtime_keys(self) -> tuple[str, ...]:
        """``deployments[].sleep`` is this service's own record about one deployment.

        It says which deployment is asleep and holds that deployment's wake token, so it
        describes the deployment it sits on and nothing else. Copying it onto a second
        deployment (the clone behind a PR preview) rolls that preview out asleep, at
        ``replicas: 0``, carrying the source's wake token as well -- which widens that
        token's blast radius beyond the one deployment it is documented to cover.
        """
        from opi.services.catalog.sleep_mode.state import DEPLOYMENT_KEY

        return (DEPLOYMENT_KEY,)

    @on(UIEvent.DEPLOYMENT_STATE)
    def report_sleep_state(self, ctx: DeploymentStateContext) -> list[DeploymentStateFact]:
        """Report that this deployment is asleep, or on its way back.

        Sleep-mode scales the application to zero and parks a waker in front of it, and
        nothing outside the service can see that. The health check and the deployment page
        read the situation from here.

        Facts, not verdicts:

        * ``sleeping`` -- the application was scaled to zero deliberately, so zero
          application pods is the intended state (``expects_no_application_pods``).
        * ``waking`` -- the transitional state. Pods are supposed to be coming back, so
          this deliberately does NOT excuse their absence; a wake that never produces
          pods must still be visible as a problem.
        * ``awake`` -- nothing to report.
        * a missing waker -- the deployment gets no waker page, so every hostname answers
          503 while it sleeps and only the button and the API wake it. Reported while awake
          too, and it rewrites the ``sleeping`` fact, which must not promise a wake on the
          first visit there is nothing to serve.

        Read from the project file (the service's own record), never from the cluster.
        """
        from opi.services.catalog.sleep_mode.state import STATE_SLEEPING, STATE_WAKING, read

        sleep = read(ctx.project_data, ctx.deployment_name)
        missing_waker = self._missing_waker_fact(ctx, sleep.state)
        facts: list[DeploymentStateFact] = []
        if sleep.state == STATE_SLEEPING:
            if missing_waker is None:
                sleeping = "de componenten zijn naar nul geschaald en worden gewekt bij het eerste bezoek."
            else:
                sleeping = (
                    'de componenten zijn naar nul geschaald en zijn te wekken met de knop "Applicatie wekken" '
                    "of via de API."
                )
            facts.append(
                DeploymentStateFact(
                    service=self.service_type.value,
                    summary=f"Deze deployment slaapt: {sleeping}",
                    expects_no_application_pods=True,
                    # Sleeping and switched off must never collapse into one word: a
                    # sleeping deployment comes back by itself on the first visit, a
                    # switched-off one waits for someone to turn it on.
                    badge="Slaapstand",
                    details={"state": sleep.state},
                )
            )
        elif sleep.state == STATE_WAKING:
            facts.append(
                DeploymentStateFact(
                    service=self.service_type.value,
                    summary="Deze deployment wordt gewekt uit de slaapstand; de componenten starten op.",
                    # Explicitly False: during a wake the pods are supposed to return, so
                    # their absence is exactly what should stay visible.
                    expects_no_application_pods=False,
                    details={"state": sleep.state, "expires-at": sleep.expires_at},
                )
            )
        if missing_waker is not None:
            facts.append(missing_waker)
        return facts

    def _missing_waker_fact(self, ctx: DeploymentStateContext, sleep_state: str) -> DeploymentStateFact | None:
        """The fact that this deployment gets no waker while sleep-mode applies to it.

        Reported while the deployment is still awake as well, and scoped to deployments
        sleep-mode actually touches (``match``, or slept by hand).
        """
        from opi.services.catalog.deployment_shutdown.state import is_shut_down
        from opi.services.catalog.sleep_mode import config as sleep_config
        from opi.services.catalog.sleep_mode.config import SleepModeConfigError
        from opi.services.catalog.sleep_mode.manifests import pick_waker, waker_candidates
        from opi.services.catalog.sleep_mode.state import STATE_AWAKE
        from opi.services.project_file_handler import ProjectFileHandler

        if is_shut_down(ctx.project_data, ctx.deployment_name):
            return None
        try:
            config = sleep_config.load(ctx.project_data, ctx.deployment.get("cluster", ""))
        except SleepModeConfigError:
            # A broken config should not break the page; the config form reports it.
            return None
        if config is None or not config.waker:
            return None
        if not config.matches(ctx.deployment_name) and sleep_state == STATE_AWAKE:
            return None

        candidates = waker_candidates(ctx.project_data, ctx.deployment, ProjectFileHandler())
        # No web component means no hostname that could 503, so nothing to report.
        if not candidates or pick_waker(candidates, config.waker_component) is not None:
            return None

        named = " en ".join(candidates)
        if config.waker_component is None:
            summary = (
                f"Deze deployment krijgt geen wekker: de web-componenten {named} komen in aanmerking en er is "
                "geen wekker-component gekozen. Tijdens de slaapstand geeft elk adres een 503. Kies bij "
                "Slaapstand configuratie onder Wekker-component het component dat bezoekers als eerste openen."
            )
        else:
            summary = (
                "Deze deployment krijgt geen wekker: het gekozen wekker-component staat niet op het web met "
                "standaard-TLS. Tijdens de slaapstand geeft elk adres een 503. Kies bij Slaapstand configuratie "
                f"onder Wekker-component een component dat wel op het web staat: {named}."
            )
        return DeploymentStateFact(
            service=self.service_type.value,
            summary=summary,
            expects_no_application_pods=False,
            details={"waker": "missing", "candidates": candidates},
        )

    @on(ActionEvent.REDEPLOY)
    async def wake_on_rollout(self, ctx: RedeployContext) -> list[str]:
        """Wake the deployment and start the sleep clock again.

        Somebody rolling something out is the strongest activity signal there is, so the
        deadline goes back to ``now + sleep-after-deploy``: a preview under active
        development keeps pushing its bedtime out instead of falling asleep between two
        pushes.

        A SLEEPING deployment does not just get a later deadline, it wakes up. New content
        that stays scaled to zero is not rolled out at all -- the pods never start, so
        nothing picks it up, and the person who pushed it sees a task that succeeded and a
        deployment that still runs the old thing. Waking costs a cold start on a deployment
        somebody just touched, which is the moment they are least likely to mind.

        The WAKING applies to every deployment sleep-mode is on for; the DEADLINE only to
        the ones ``match`` selects. Those are two different questions. New content that
        stays scaled to zero is not rolled out whatever the scope says, so a deployment
        slept by hand outside the scope must wake here too. But a bedtime is the
        sweeper's business, and the sweeper ignores an unmatched deployment: stamping one
        anyway leaves a deadline that is long past by the time somebody adds a matching
        pattern, and the deployment drops asleep on the sweeper's first look.

        No-op when sleep-mode is off for this cluster/project.
        """
        from datetime import UTC, datetime

        from opi.services.catalog.sleep_mode import config as sleep_config
        from opi.services.catalog.sleep_mode import service as sleep_service
        from opi.services.catalog.sleep_mode.state import STATE_AWAKE, read

        config = sleep_config.load(ctx.project_data, ctx.cluster)
        if config is None:
            return []

        was = read(ctx.project_data, ctx.deployment_name).state
        if config.matches(ctx.deployment_name):
            sleep_service.set_sleep_deadline(
                ctx.project_data, ctx.deployment_name, datetime.now(UTC), config.sleep_after_deploy_delta
            )
        else:
            sleep_service.wake_without_deadline(ctx.project_data, ctx.deployment_name)
        if was == STATE_AWAKE:
            # A deadline that moves on a deployment that is already awake is not something
            # a user needs told; only a state change is.
            return []
        return ["Deze deployment sliep en is gewekt, want er is nieuwe inhoud uitgerold."]

    def config_form_section(self, layer: ConfigLayer) -> FormSection | None:
        if layer is not ConfigLayer.PROJECT:
            return None
        # Built once and cached so consumers comparing section identity keep one object.
        cached = getattr(self, "_config_section_cache", None)
        if cached is None:
            from opi.forms.visualizers.sections import FormSection
            from opi.services.catalog.sleep_mode.editables import SLEEP_MODE_EDITABLES
            from opi.services.catalog.sleep_mode.visualizers import SLEEP_MODE_VISUALIZERS

            cached = FormSection(
                section_id="sleep-mode-config",
                title="Slaapstand configuratie",
                icon="klok",
                description="Instellingen voor de slaapstand en het wekken",
                visible=self._config_selected,
                post_save_action="process_project",
                editables=SLEEP_MODE_VISUALIZERS,
                layout=[editable.yaml_path for editable in SLEEP_MODE_EDITABLES],
            )
            self._config_section_cache = cached
        return cached


# Bind the wake button onto the bound ServiceDefinition. Done here (not in services.py)
# The wake button lives in actions.py, which imports this package for its config and
# state helpers -- so it cannot be imported before the class exists. The definition is a
# mutable dataclass and the registry imports this module at startup, before any request.
from opi.services.catalog.sleep_mode.actions import sleep_actions  # noqa: E402  # bound after the class, see above

if TYPE_CHECKING:
    from opi.forms.editables.editable import Editable
    from opi.forms.visualizers.sections import FormSection

SleepModeService.definition.actions_provider = sleep_actions
