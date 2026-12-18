"""A service may contribute state about a deployment; it may never contribute a verdict.

RC-28 step 1. A deployment can be in a situation one service caused -- sleep-mode scales
the application to zero and parks a waker in front of it -- and until now nothing outside
that service knew. Generic code had to infer the situation from the cluster, which is how
a waker's ImagePullBackOff got reported as the component's own failure.

The hook returns FACTS. That is the load-bearing part: if "I am asleep" could be phrased
as "and therefore healthy", a service with a stale state would hide a real outage. The
tests below hold both halves: the fact arrives, and there is no way to say "healthy".
"""

from __future__ import annotations

import dataclasses
import logging
from typing import TYPE_CHECKING

from opi.services.catalog.base import DeploymentStateFact
from opi.services.catalog.sleep_mode.state import STATE_SLEEPING, STATE_WAKING, SleepState, write
from opi.services.deployment_state import collect_deployment_state
from opi.services.registry import listeners
from opi.services.services_enums import ServiceType, UIEvent

if TYPE_CHECKING:
    import pytest


def _project(sleep_state: str | None = None) -> dict:
    project_data: dict = {
        "name": "productie",
        "services": ["sleep-mode"],
        "components": [{"name": "frontend"}],
        "deployments": [{"name": "productie", "cluster": "odcn-production", "namespace": "productie"}],
    }
    if sleep_state is not None:
        write(project_data, "productie", SleepState(state=sleep_state, expires_at="2026-08-05T12:00:00+00:00"))
    return project_data


class TestSleepModeReportsItsState:
    def test_a_sleeping_deployment_says_it_sleeps_and_expects_no_pods(self) -> None:
        """The plan's step-1 verification: a sleeping deployment reports that it sleeps
        and that zero application pods is the intended state."""
        state = collect_deployment_state(_project(STATE_SLEEPING), "productie")

        assert [fact.service for fact in state.facts] == [ServiceType.SLEEP_MODE.value]
        assert "slaapt" in state.facts[0].summary
        assert state.expects_no_application_pods is True

    def test_waking_reports_the_situation_but_still_expects_pods(self) -> None:
        """The in-between state named in the plan. During a wake the pods are supposed to
        come back, so their absence must stay visible instead of being excused."""
        state = collect_deployment_state(_project(STATE_WAKING), "productie")

        assert len(state.facts) == 1
        assert "gewekt" in state.facts[0].summary
        assert state.expects_no_application_pods is False

    def test_an_awake_deployment_reports_nothing(self) -> None:
        state = collect_deployment_state(_project(), "productie")

        assert state.facts == []
        assert state.expects_no_application_pods is False

    def test_state_is_reported_even_when_the_project_does_not_list_sleep_mode(self) -> None:
        """Sleep-mode can be switched on per cluster without a project selecting it. The
        deployment's recorded state is what counts, so a selection filter here would drop
        the state of exactly the deployments that are asleep."""
        project_data = _project(STATE_SLEEPING)
        project_data["services"] = []

        assert collect_deployment_state(project_data, "productie").expects_no_application_pods is True

    def test_an_unknown_deployment_yields_empty_state(self) -> None:
        assert collect_deployment_state(_project(STATE_SLEEPING), "bestaat-niet").facts == []


class TestAServiceCannotDeclareADeploymentHealthy:
    def test_the_fact_has_no_health_verdict_field(self) -> None:
        """The guard the plan asks for: this test fails the moment someone adds a way for
        a service to call a deployment healthy. The health check must reach that
        conclusion itself, from the facts."""
        field_names = {field.name for field in dataclasses.fields(DeploymentStateFact)}

        # ``badge`` (RC-35) is the word the card shows, not a verdict: it says what the
        # situation is called, never whether it is good. ``superseded_by_component_details``
        # is likewise about the display and not about health: it says this fact repeats a
        # per-component listing, so a display that shows that listing may leave it out.
        assert field_names == {
            "service",
            "summary",
            "expects_no_application_pods",
            "badge",
            "superseded_by_component_details",
            "details",
        }
        for forbidden in ("healthy", "health", "ok", "verdict", "status"):
            assert forbidden not in field_names

    def test_the_only_consequence_is_about_absent_pods(self) -> None:
        """``expects_no_application_pods`` says the application's pods are meant to be
        absent -- nothing about pods that ARE running. A problem observed on a real
        application pod therefore stays a problem, whatever a service reports."""
        fact = DeploymentStateFact(service="sleep-mode", summary="slaapt", expects_no_application_pods=True)

        assert dataclasses.asdict(fact)["details"] == {}
        assert fact.expects_no_application_pods is True


class TestTheEventIsRegistryDriven:
    def test_participation_is_derived_from_declaring_a_handler(self) -> None:
        """Same rule as AFTER_SYNC: a service is in because it declares a handler for the
        event, never because a list somewhere names it."""
        participants = listeners(UIEvent.DEPLOYMENT_STATE)

        assert ServiceType.SLEEP_MODE in {service.service_type for service in participants}
        assert all(service.listens_to(UIEvent.DEPLOYMENT_STATE) for service in participants)


class TestHighAvailabilityReportsWhatReallyRuns:
    """RC-629: the "HA" badge next to the health verdict, for a deployment that really runs
    more than one instance of something. Part of it is still serving traffic, so the verdict
    itself stays the thing to report.
    """

    def _project(self, *, switch: bool = False, persistent: bool = False) -> dict:
        component: dict = {"name": "web", "type": "single", "services": ["publish-on-web"]}
        services: list = ["publish-on-web", "high-availability"]
        if persistent:
            services.append("persistent-storage")
            component["services"] = [
                "publish-on-web",
                {"persistent-storage": {"config": [{"name": "data", "size": "1Gi", "mount-path": "/data"}]}},
            ]
        deployment: dict = {
            "name": "productie",
            "cluster": "odcn-production",
            "namespace": "proj",
            "components": [{"reference": "web", "image": "ghcr.io/org/web:1"}],
        }
        if switch:
            deployment["services"] = [{"name": "high-availability", "config": {"enabled": True}}]
        return {"name": "proj", "services": services, "components": [component], "deployments": [deployment]}

    def test_the_switch_puts_the_badge_next_to_the_verdict(self) -> None:
        state = collect_deployment_state(self._project(switch=True), "productie")

        assert state.accompanying_badges == ["HA"]
        assert state.replacing_badges == []
        assert state.expects_no_application_pods is False
        # The summary names every component with its count: the card hangs it on the tag as
        # a hover, so the reader sees which component is covered without opening the page.
        assert state.summaries[0] == "web: 2 instanties"
        assert state.accompanying_facts[0].summary == state.summaries[0]

    def test_without_the_switch_there_is_no_badge(self) -> None:
        assert collect_deployment_state(self._project(), "productie").facts == []

    def test_a_deployment_held_at_one_pod_by_storage_claims_nothing(self) -> None:
        """The switch is on and nothing runs twice, so the word would say the opposite of
        what is true."""
        state = collect_deployment_state(self._project(switch=True, persistent=True), "productie")

        assert state.facts == []

    def test_collecting_the_state_terminates(self) -> None:
        """The fact is derived from the pod-shape answers and not from ``derive_pod_shape``,
        which reads this very state."""
        assert collect_deployment_state(self._project(switch=True), "productie").facts


def _waker_project(
    *,
    components: list[dict] | None = None,
    sleep_config: dict | None = None,
    sleep_state: str | None = None,
    shut_down: bool = False,
) -> dict:
    """A sandbox project whose deployment ``pr-1`` matches sleep-mode, two web components."""
    comps = (
        components
        if components is not None
        else [
            {"name": "frontend", "services": ["publish-on-web"]},
            {"name": "backend", "services": ["publish-on-web"]},
        ]
    )
    deployment: dict = {
        "name": "pr-1",
        "cluster": "sandboxed-local",
        "namespace": "preview",
        "components": [{"reference": comp["name"]} for comp in comps],
    }
    if shut_down:
        deployment["shutdown"] = {"reason": "handmatig uit"}
    project_data: dict = {
        "name": "preview",
        "services": [{"name": "sleep-mode", "config": {"enabled": True, "match": ["pr-*"], **(sleep_config or {})}}],
        "components": comps,
        "deployments": [deployment],
    }
    if sleep_state is not None:
        write(project_data, "pr-1", SleepState(state=sleep_state))
    return project_data


def _waker_facts(project_data: dict) -> list[DeploymentStateFact]:
    return [fact for fact in collect_deployment_state(project_data, "pr-1").facts if fact.details.get("waker")]


class TestSleepModeReportsAMissingWaker:
    """A deployment that gets no waker says so on its deployment page."""

    def test_two_web_components_without_a_choice_is_reported(self) -> None:
        facts = _waker_facts(_waker_project())

        assert len(facts) == 1
        assert facts[0].service == ServiceType.SLEEP_MODE.value
        assert "frontend en backend" in facts[0].summary
        assert "Wekker-component" in facts[0].summary
        assert facts[0].badge is None
        assert facts[0].expects_no_application_pods is False
        assert facts[0].details == {"waker": "missing", "candidates": ["frontend", "backend"]}

    def test_a_chosen_component_that_is_not_on_the_web_is_reported(self) -> None:
        project_data = _waker_project(
            components=[
                {"name": "frontend", "services": ["publish-on-web"]},
                {"name": "worker", "services": []},
            ],
            sleep_config={"waker-component": "worker"},
        )

        facts = _waker_facts(project_data)

        assert len(facts) == 1
        assert "standaard-TLS" in facts[0].summary
        assert facts[0].details == {"waker": "missing", "candidates": ["frontend"]}

    def test_a_deployment_outside_match_that_sleeps_by_hand_is_reported(self) -> None:
        """Slept by hand, so the 503 is real even though the sweeper ignores it."""
        project_data = _waker_project(sleep_config={"match": ["acceptatie"]}, sleep_state=STATE_SLEEPING)

        assert len(_waker_facts(project_data)) == 1

    def test_one_web_component_gets_a_waker_so_nothing_is_reported(self) -> None:
        assert _waker_facts(_waker_project(components=[{"name": "frontend", "services": ["publish-on-web"]}])) == []

    def test_without_a_web_component_there_is_no_host_to_report_on(self) -> None:
        assert _waker_facts(_waker_project(components=[{"name": "worker", "services": []}])) == []

    def test_waker_false_is_the_owners_choice(self) -> None:
        assert _waker_facts(_waker_project(sleep_config={"waker": False})) == []

    def test_a_valid_choice_is_not_reported(self) -> None:
        assert _waker_facts(_waker_project(sleep_config={"waker-component": "backend"})) == []

    def test_an_awake_deployment_outside_match_is_not_reported(self) -> None:
        """Sleep-mode never touches it, so the notice would mean nothing."""
        assert _waker_facts(_waker_project(sleep_config={"match": ["acceptatie"]})) == []

    def test_a_switched_off_deployment_is_not_reported(self) -> None:
        assert _waker_facts(_waker_project(shut_down=True)) == []

    def test_a_broken_config_reports_nothing_and_does_not_raise(self) -> None:
        assert _waker_facts(_waker_project(sleep_config={"waker-component": "does-not-exist"})) == []

    def test_the_badges_are_unchanged_and_the_hook_logs_nothing(self, caplog: pytest.LogCaptureFixture) -> None:
        """The page asks the pure rule, so a render leaves no warning in OPI's log."""
        project_data = _waker_project(sleep_state=STATE_SLEEPING)

        with caplog.at_level(logging.WARNING):
            state = collect_deployment_state(project_data, "pr-1")

        assert state.replacing_badges == ["Slaapstand"]
        assert state.accompanying_badges == []
        assert caplog.records == []


class TestTheSleepingFactMatchesReality:
    def test_sleeping_without_a_waker_does_not_promise_the_first_visit(self) -> None:
        facts = collect_deployment_state(_waker_project(sleep_state=STATE_SLEEPING), "pr-1").facts
        sleeping = next(fact for fact in facts if fact.badge == "Slaapstand")

        assert "eerste bezoek" not in sleeping.summary
        assert "Applicatie wekken" in sleeping.summary

    def test_sleeping_with_a_waker_keeps_the_first_visit_promise(self) -> None:
        project_data = _waker_project(sleep_config={"waker-component": "backend"}, sleep_state=STATE_SLEEPING)
        facts = collect_deployment_state(project_data, "pr-1").facts
        sleeping = next(fact for fact in facts if fact.badge == "Slaapstand")

        assert "eerste bezoek" in sleeping.summary
