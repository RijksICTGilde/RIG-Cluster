"""The resource tuner sizes the sidecars of a pod, each as a container of its own.

Why this file exists
--------------------
The tuner looked at the container ``app`` and at nothing else. Two consequences, and the
second is the worse one:

* a sidecar (the WAF, the authorization wall) was never measured and never adjusted: its
  resources were whatever its template said, for every component on every cluster;
* an OOM was read off the POD and not off the container, so a sidecar hitting its own
  limit raised the memory of the application container next to it. The application grew
  for a problem it did not have, and the sidecar kept crashing.

What is measured here: the attribution per container (the Prometheus route and the pod
watcher), the measurement per container, the write into ``sidecar-resources``, the render
of that override onto the right container, the opt-out, the per-sweep limit, and the
guard that a newly added sidecar is tunable at all.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml
from opi.connectors.vpa import VpaContainerRecommendation, parse_k8s_cpu_to_m
from opi.generation.manifests import render_template
from opi.manager.project.manifests.contributions import apply_manifest_contributions
from opi.services.catalog.base import APPLICATION_CONTAINER_NAME, ManifestContext
from opi.services.oom_watcher import ComponentFailure, check_pod_health, component_health_from_oom_failures
from opi.services.project_file_handler import ProjectFileHandler
from opi.services.registry import get_service, manifest_services
from opi.services.resource_analyzer import _k8s_memory_to_mb
from opi.services.resource_tuning_service import (
    SidecarChangeBudget,
    apply_resource_tuning,
    deployment_component_targets,
)
from opi.services.services_enums import ServiceType
from opi.services.sidecars import component_sidecars

MANIFESTS_DIR = Path(__file__).resolve().parents[1] / "manifests"

WAF = ServiceType.WEB_APPLICATION_FIREWALL.value
WALL = ServiceType.AUTHORIZATION_WALL.value
PUBLISH = ServiceType.PUBLISH_ON_WEB.value

_PROJECT = "demo"
_CLUSTER = "odcn-production"
_NAMESPACE = "rig-prd-demo"
_DEPLOYMENT = "productie"
_COMPONENT = "web"

#: What the application container is declared at, so a change to it is recognisable.
_APP_LIMIT = "512Mi"
_APP_REQUEST = "128Mi"
#: The limit the firewall sidecar is declared at (its SidecarSpec in the WAF service).
_WAF_LIMIT = "512Mi"


def _project(
    *,
    services: list[str] | None = None,
    auto_tune: bool | None = None,
    deployments: int = 1,
    sidecar_override: dict[str, str] | None = None,
) -> dict[str, Any]:
    """A project whose component sits behind the firewall, so its pod carries that sidecar."""
    component_services = services if services is not None else [PUBLISH, WAF]
    component: dict[str, Any] = {
        "reference": _COMPONENT,
        "resources": {"limits": {"memory": _APP_LIMIT, "cpu": "1"}, "requests": {"memory": _APP_REQUEST, "cpu": "50m"}},
    }
    if auto_tune is not None:
        component["auto-tune-resources"] = auto_tune
    if sidecar_override is not None:
        component["sidecar-resources"] = {
            WAF: {
                "requests": {"memory": sidecar_override["requests_memory"]},
                "limits": {"memory": sidecar_override["limits_memory"]},
            }
        }
    return {
        "name": _PROJECT,
        "services": component_services,
        "components": [{"name": _COMPONENT, "services": component_services}],
        "deployments": [
            {
                "name": f"{_DEPLOYMENT}-{index}" if deployments > 1 else _DEPLOYMENT,
                "cluster": _CLUSTER,
                "namespace": _PROJECT,
                "components": [json.loads(json.dumps(component))],
            }
            for index in range(deployments)
        ],
    }


def _connector(
    *, measured_mi: float, oom_container: str | None = None, per_container: dict[str, float] | None = None
) -> Any:
    """Prometheus: a measurement per container, and an OOM for one container at most."""
    queries: list[str] = []

    def measurement(query: str) -> float:
        scope = re.search(r'container="([^"]+)"', query)
        if scope is None or per_container is None:
            return measured_mi
        return per_container.get(scope.group(1), measured_mi)

    async def answer(query: str) -> list[dict[str, Any]]:
        queries.append(query)
        if "kube_pod_container_status_last_terminated_reason" in query:
            # Like Prometheus: a query scoped to the pod answers for every container of it,
            # a query scoped to a container only for that one.
            if oom_container is None:
                return []
            scope = re.search(r'container="([^"]+)"', query)
            if scope is not None and scope.group(1) != oom_container:
                return []
            return [{"metric": {"container": oom_container}, "value": [0, "1"]}]
        return [{"value": [0, str(measurement(query) * 1024 * 1024)]}]

    return SimpleNamespace(is_connected=True, query=answer, queries=queries)


async def _tune(
    project: dict[str, Any],
    connector: Any,
    *,
    oom_components: list[str] | None = None,
    oom_containers: dict[str, list[str]] | None = None,
    sidecar_budget: SidecarChangeBudget | None = None,
) -> list[dict[str, str]]:
    """Run the tuning core against a fake Prometheus and a fake cluster."""
    kubectl = MagicMock(
        get_deployment_conditions=AsyncMock(return_value=[{"type": "Available", "status": "True"}]),
        get_vpa_recommendation=AsyncMock(return_value=None),
    )
    with (
        patch("opi.services.resource_tuning_service.get_metrics_connector", AsyncMock(return_value=connector)),
        patch("opi.services.resource_tuning_service.KubectlConnector", return_value=kubectl),
        patch("opi.services.resource_tuning_service.get_prefixed_namespace", return_value=_NAMESPACE),
    ):
        changes, _ = await apply_resource_tuning(
            project,
            ProjectFileHandler(),
            None,
            oom_components,
            oom_containers=oom_containers,
            sidecar_budget=sidecar_budget,
        )
    return changes


def _sidecar_resources(project: dict[str, Any], deployment: str = _DEPLOYMENT) -> dict[str, Any]:
    deployments = {dep["name"]: dep for dep in project["deployments"]}
    return deployments[deployment]["components"][0].get("sidecar-resources") or {}


def _app_resources(project: dict[str, Any], deployment: str = _DEPLOYMENT) -> dict[str, Any]:
    deployments = {dep["name"]: dep for dep in project["deployments"]}
    return deployments[deployment]["components"][0]["resources"]


# ---------------------------------------------------------------------------
# Which containers are tuned at all
# ---------------------------------------------------------------------------


def test_the_targets_of_a_component_are_its_app_container_and_its_sidecars() -> None:
    targets = deployment_component_targets(_project(), _COMPONENT)

    assert [target.container for target in targets] == [APPLICATION_CONTAINER_NAME, WAF]


def test_a_component_without_a_fronting_service_has_only_its_app_container() -> None:
    targets = deployment_component_targets(_project(services=[PUBLISH]), _COMPONENT)

    assert [target.container for target in targets] == [APPLICATION_CONTAINER_NAME]


# ---------------------------------------------------------------------------
# The attribution of an OOM, which is the part that was wrong
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_oom_of_the_firewall_raises_the_firewall_and_not_the_application() -> None:
    """The misattribution this task exists for: the application grew for the WAF's OOM."""
    project = _project()
    changes = await _tune(
        project,
        _connector(measured_mi=40.0, oom_container=WAF),
        oom_components=[_COMPONENT],
        oom_containers={_COMPONENT: [WAF]},
    )

    assert [change["container"] for change in changes] == [WAF], (
        f"the OOM of the firewall did not land on the firewall: {changes}"
    )
    assert _app_resources(project)["limits"]["memory"] == _APP_LIMIT, (
        "the application container was raised for an OOM of the sidecar next to it"
    )
    assert _sidecar_resources(project)[WAF]["limits"]["memory"] != _WAF_LIMIT, (
        "the firewall kept the limit it was already OOM-killed at"
    )


@pytest.mark.asyncio
async def test_an_oom_of_the_application_leaves_the_firewall_alone() -> None:
    """The other direction: a sidecar is not raised for the application's problem."""
    project = _project()
    changes = await _tune(
        project,
        _connector(measured_mi=600.0, oom_container=APPLICATION_CONTAINER_NAME),
        oom_components=[_COMPONENT],
        oom_containers={_COMPONENT: [APPLICATION_CONTAINER_NAME]},
    )

    assert [change["container"] for change in changes] == [APPLICATION_CONTAINER_NAME]
    assert _sidecar_resources(project) == {}, "the firewall was tuned for an OOM of the application"


@pytest.mark.asyncio
async def test_an_oom_of_an_unknown_container_tunes_nothing(caplog: pytest.LogCaptureFixture) -> None:
    """An init container is neither the application nor a sidecar: it raises neither."""
    project = _project()
    with caplog.at_level("WARNING"):
        changes = await _tune(
            project,
            _connector(measured_mi=40.0),
            oom_components=[_COMPONENT],
            oom_containers={_COMPONENT: ["init-vault"]},
        )

    assert changes == []
    assert _sidecar_resources(project) == {}
    assert _app_resources(project)["limits"]["memory"] == _APP_LIMIT
    assert "init-vault" in caplog.text


@pytest.mark.asyncio
async def test_a_sweep_does_not_read_the_sidecars_oom_as_the_applications() -> None:
    """The nightly route: the OOM query is per container, so the application stays put.

    ``kube_pod_container_status_last_terminated_reason`` was filtered on the pod, and an
    OOM anywhere in that pod made the sweep force an increase of the application container
    (an OOM skips the deadband and multiplies the current limit).
    """
    project = _project()
    changes = await _tune(project, _connector(measured_mi=40.0, oom_container=WAF))

    raised_by_oom = [change["container"] for change in changes if change["has_oom_kills"] == "True"]
    assert raised_by_oom == [WAF], f"the OOM of the firewall was attributed to another container: {changes}"
    # The application is sized on its own 40Mi measurement, so it goes down, never up.
    assert _k8s_memory_to_mb(_app_resources(project)["limits"]["memory"]) < _k8s_memory_to_mb(_APP_LIMIT), (
        "the application container was raised for an OOM of the sidecar next to it"
    )


def test_the_pod_watcher_names_the_container_that_was_killed() -> None:
    """``check_pod_health`` read the container name but reported only "the pod OOM'd"."""
    pod = {
        "metadata": {"name": "productie-web-abc-1", "creationTimestamp": "2026-12-01T08:00:00Z", "labels": {}},
        "status": {
            "containerStatuses": [
                {"name": APPLICATION_CONTAINER_NAME, "lastState": {}, "state": {}},
                {"name": WAF, "lastState": {"terminated": {"reason": "OOMKilled", "exitCode": 137}}, "state": {}},
            ]
        },
    }
    with patch("opi.services.oom_watcher.KubectlConnector") as kubectl_class:
        kubectl = MagicMock(run_command=AsyncMock(return_value=(json.dumps({"items": [pod]}), "", 0)))
        kubectl_class.return_value = kubectl
        kubectl_class.is_connected = True
        import asyncio

        result = asyncio.run(check_pod_health(_NAMESPACE, "productie-web"))

    assert result.oom_detected is True
    assert result.oom_containers == [WAF], f"the killed container was not reported: {result.oom_containers}"


def test_two_killed_containers_of_one_component_fold_into_one_observation() -> None:
    """The hook reads one entry per component, so both containers have to fit in it."""
    failures = [
        ComponentFailure(
            component_name="productie-web",
            failure_type="oom",
            message="OOM kill detected",
            component_reference=_COMPONENT,
            container_name=container,
        )
        for container in (APPLICATION_CONTAINER_NAME, WAF)
    ]

    health = component_health_from_oom_failures(failures)

    assert list(health) == [_COMPONENT]
    assert health[_COMPONENT].oom_containers == [APPLICATION_CONTAINER_NAME, WAF]


# ---------------------------------------------------------------------------
# What is measured, and where it is written
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_queries_of_a_sidecar_filter_on_its_own_container() -> None:
    connector = _connector(measured_mi=40.0)
    await _tune(_project(), connector)

    for container in (APPLICATION_CONTAINER_NAME, WAF):
        assert any(f'container="{container}"' in query for query in connector.queries), (
            f"no query filters on container {container}: {connector.queries}"
        )


@pytest.mark.asyncio
async def test_each_container_is_sized_on_its_own_measurement() -> None:
    """Every memory query carries the container, so two containers of one pod differ."""
    project = _project()
    changes = await _tune(
        project, _connector(measured_mi=0.0, per_container={APPLICATION_CONTAINER_NAME: 300.0, WAF: 120.0})
    )

    measured = {change["container"]: change["max_observed_memory_mb"] for change in changes}
    assert measured == {APPLICATION_CONTAINER_NAME: "300", WAF: "120"}, (
        f"a container was sized on another container's measurement: {measured}"
    )


@pytest.mark.asyncio
async def test_the_vpa_of_a_sidecar_is_read_for_its_own_container() -> None:
    """The VPA object carries every container; reading only ``app`` leaves a sidecar blind.

    The VPA route cannot be measured on the sandbox (no VPA there), so this fixes the
    container name the recommendation is read under.
    """
    kubectl = MagicMock(
        get_deployment_conditions=AsyncMock(return_value=[{"type": "Available", "status": "True"}]),
        get_vpa_recommendation=AsyncMock(return_value=None),
    )
    with (
        patch(
            "opi.services.resource_tuning_service.get_metrics_connector",
            AsyncMock(return_value=_connector(measured_mi=40.0)),
        ),
        patch("opi.services.resource_tuning_service.KubectlConnector", return_value=kubectl),
        patch("opi.services.resource_tuning_service.get_prefixed_namespace", return_value=_NAMESPACE),
        patch("opi.services.resource_tuning_service.supports_vpa", return_value=True),
    ):
        await apply_resource_tuning(_project(), ProjectFileHandler(), None)

    containers = [call.args[2] for call in kubectl.get_vpa_recommendation.call_args_list]
    assert containers == [APPLICATION_CONTAINER_NAME, WAF], f"the VPA was not read per container: {containers}"


@pytest.mark.asyncio
async def test_a_tuned_sidecar_is_written_under_its_own_name() -> None:
    project = _project()
    await _tune(project, _connector(measured_mi=140.0))

    stored = _sidecar_resources(project)
    assert list(stored) == [WAF], f"the sidecar resources were not written per sidecar: {stored}"
    assert stored[WAF]["requests"]["memory"], "the request of the sidecar was not written"
    assert stored[WAF]["history"][0]["source"] == "auto-tune"


@pytest.mark.asyncio
async def test_a_sidecar_is_never_tuned_below_what_its_service_declares() -> None:
    """The declared request is the floor: the measurement window can miss the boot peak.

    An override well above the declaration, and a measurement well below it: the decrease
    goes through, but stops at what the service declares.
    """
    project = _project(sidecar_override={"requests_memory": "300Mi", "limits_memory": "400Mi"})
    await _tune(project, _connector(measured_mi=10.0))

    declared = next(spec for spec in component_sidecars(project, _COMPONENT) if spec.name == WAF)
    stored = _sidecar_resources(project)[WAF]
    assert stored["requests"]["memory"] == declared.resources["requests_memory"], (
        f"the sidecar was tuned below its declared request: {stored}"
    )


@pytest.mark.asyncio
async def test_a_sidecars_cpu_request_also_holds_above_its_declared_floor() -> None:
    """The CPU side of the sidecar floor: a VPA target well below what the service
    declares must not pull the sidecar's CPU request under that declaration, mirroring
    the memory floor above.

    Starts from a CPU request well ABOVE the declared floor, so the hold is visible as a
    change (floor-clamped, not a no-op): without it the recommendation would drop further.
    """
    project = _project(sidecar_override={"requests_memory": "140Mi", "limits_memory": "264Mi"})
    project["deployments"][0]["components"][0]["sidecar-resources"][WAF]["requests"]["cpu"] = "200m"
    project["deployments"][0]["components"][0]["sidecar-resources"][WAF]["limits"]["cpu"] = "500m"
    vpa = VpaContainerRecommendation(
        container_name=WAF,
        target_cpu_m=5.0,
        target_memory_mi=140.0,
        lower_cpu_m=5.0,
        lower_memory_mi=140.0,
        upper_cpu_m=5.0,
        upper_memory_mi=140.0,
    )

    async def vpa_for(_namespace: str, _name: str, container: str) -> VpaContainerRecommendation | None:
        return vpa if container == WAF else None

    kubectl = MagicMock(
        get_deployment_conditions=AsyncMock(return_value=[{"type": "Available", "status": "True"}]),
        get_vpa_recommendation=AsyncMock(side_effect=vpa_for),
    )
    with (
        patch(
            "opi.services.resource_tuning_service.get_metrics_connector",
            AsyncMock(return_value=_connector(measured_mi=140.0)),
        ),
        patch("opi.services.resource_tuning_service.KubectlConnector", return_value=kubectl),
        patch("opi.services.resource_tuning_service.get_prefixed_namespace", return_value=_NAMESPACE),
        patch("opi.services.resource_tuning_service.supports_vpa", return_value=True),
    ):
        await apply_resource_tuning(project, ProjectFileHandler(), None)

    declared = next(spec for spec in component_sidecars(project, _COMPONENT) if spec.name == WAF)
    stored = _sidecar_resources(project)[WAF]
    assert parse_k8s_cpu_to_m(stored["requests"]["cpu"]) >= parse_k8s_cpu_to_m(declared.resources["requests_cpu"]), (
        f"the sidecar's CPU request was tuned below its declared floor: {stored}"
    )


@pytest.mark.asyncio
async def test_the_opt_out_of_a_component_covers_its_sidecars() -> None:
    """``auto-tune-resources: false`` is about the pod, not about one container of it."""
    project = _project(auto_tune=False)
    changes = await _tune(project, _connector(measured_mi=140.0))

    assert changes == []
    assert _sidecar_resources(project) == {}


@pytest.mark.asyncio
async def test_the_repair_of_a_sidecar_leaves_the_oom_disable_of_the_component_alone() -> None:
    """A disable is component-wide, and a sidecar below its declared floor is in repair for
    as long as the pod is down. Clearing the disable on that repair lifted the brake the
    component was put behind, while the application container itself had recovered nothing."""
    project = _project(sidecar_override={"requests_memory": "16Mi", "limits_memory": "32Mi"})
    component = project["deployments"][0]["components"][0]
    component["disabled"] = True
    component["disabled-reason"] = "OOMKilled: 3 restarts"

    kubectl = MagicMock(
        get_deployment_conditions=AsyncMock(return_value=[{"type": "Available", "status": "False"}]),
        get_vpa_recommendation=AsyncMock(return_value=None),
    )
    with (
        patch(
            "opi.services.resource_tuning_service.get_metrics_connector",
            AsyncMock(return_value=_connector(measured_mi=20.0)),
        ),
        patch("opi.services.resource_tuning_service.KubectlConnector", return_value=kubectl),
        patch("opi.services.resource_tuning_service.get_prefixed_namespace", return_value=_NAMESPACE),
    ):
        await apply_resource_tuning(project, ProjectFileHandler(), None)

    assert component["disabled"] is True
    assert component["disabled-reason"] == "OOMKilled: 3 restarts"
    assert _sidecar_resources(project)[WAF]["limits"]["memory"] == _WAF_LIMIT, "the repair itself must still happen"


# ---------------------------------------------------------------------------
# The limit per sweep
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_sweep_gives_at_most_the_allowed_number_of_deployments_a_sidecar_change() -> None:
    project = _project(deployments=3)
    budget = SidecarChangeBudget(remaining=2)

    changes = await _tune(project, _connector(measured_mi=140.0), sidecar_budget=budget)

    sidecar_changes = [change for change in changes if change["container"] == WAF]
    assert len(sidecar_changes) == 2, f"the limit of 2 deployments was not held: {sidecar_changes}"
    assert budget.deferred == 1
    assert len([dep for dep in project["deployments"] if dep["components"][0].get("sidecar-resources")]) == 2


@pytest.mark.asyncio
async def test_an_oom_increase_of_a_sidecar_ignores_the_limit() -> None:
    """A crashing sidecar must not wait for a free slot the night after."""
    project = _project()
    budget = SidecarChangeBudget(remaining=0)

    changes = await _tune(
        project,
        _connector(measured_mi=40.0, oom_container=WAF),
        oom_components=[_COMPONENT],
        oom_containers={_COMPONENT: [WAF]},
        sidecar_budget=budget,
    )

    assert [change["container"] for change in changes] == [WAF]
    assert budget.deferred == 0


# ---------------------------------------------------------------------------
# The render, and the guard on every sidecar there is
# ---------------------------------------------------------------------------


_KEYCLOAK_SECRET = SimpleNamespace(
    discovery_url="https://keycloak.example.nl/realms/demo/.well-known/openid-configuration",
    client_id="demo-client",
)


def _render_pod(services: list[str], *, overrides: dict[str, dict[str, str]] | None = None) -> dict[str, Any]:
    """The pod spec of one component, built the way the manager builds it."""
    variables: dict[str, Any] = {
        "name": "productie-web",
        "deployment_name": _DEPLOYMENT,
        "component_name": _COMPONENT,
        "namespace": _NAMESPACE,
        "hostname": "web.example.nl",
        "project": {"name": _PROJECT},
        "cluster": _CLUSTER,
        "pod_replacement_mode": "RollingUpdate",
        "replicas": 1,
        "imageURL": "ghcr.io/org/app:1",
        "imagePullPolicy": "IfNotPresent",
        "application_port": 8080,
        "service_port": 8080,
        "inbound_ports": [8080],
        "probe_scheme": "tcp",
        "probe_port": None,
        "path": "/",
        "enable_tls": True,
        "storage_configs": [],
        "env_vars": {},
        "env_from_secrets": [],
        "attachment_secret_mounts": [],
        "ca_config": None,
        "metrics_config": None,
        "command": None,
        "security": None,
        "resources_requests_memory": _APP_REQUEST,
        "resources_requests_cpu": "50m",
        "resources_limits_memory": _APP_LIMIT,
        "resources_limits_cpu": "1",
        "sidecar_resources": dict(overrides or {}),
    }
    ctx = ManifestContext(
        deployment_name=_DEPLOYMENT,
        project_data={"services": services},
        unique_name="productie-web",
        cluster=_CLUSTER,
        get_secret=lambda *_args, **_kwargs: _KEYCLOAK_SECRET,
        component_def={"name": _COMPONENT, "services": services},
    )
    contributions = [get_service(ServiceType(service)).contribute_manifest_context(ctx) for service in services]
    apply_manifest_contributions(variables, contributions)
    deployment = yaml.safe_load(render_template("deployment.yaml.jinja", variables))
    return deployment["spec"]["template"]["spec"]


@pytest.mark.parametrize("sidecar", [WAF, WALL])
def test_the_override_renders_on_that_container_and_on_no_other(sidecar: str) -> None:
    override = {"requests_memory": "111Mi", "requests_cpu": "111m", "limits_memory": "222Mi", "limits_cpu": "222m"}
    pod = _render_pod([WALL, WAF], overrides={sidecar: override})

    containers = {container["name"]: container for container in pod["containers"]}
    assert containers[sidecar]["resources"] == {
        "requests": {"memory": "111Mi", "cpu": "111m"},
        "limits": {"memory": "222Mi", "cpu": "222m"},
    }
    for name, container in containers.items():
        if name != sidecar:
            assert container["resources"]["limits"]["memory"] != "222Mi", f"the override also landed on {name}"


def test_the_manifest_build_merges_the_tuned_override_onto_the_declared_default() -> None:
    """``_sidecar_resources`` in the manifest build is the merge the application
    container already gets (its catalog declaration plus its deployment override); a
    sidecar has to go through the same merge, reading its override from
    ``sidecar-resources`` instead of ``resources``.
    """
    from opi.manager.project.manifests.application import _sidecar_resources

    file_handler = ProjectFileHandler()
    project = _project()
    declared = next(spec for spec in component_sidecars(project, _COMPONENT) if spec.name == WAF)
    file_handler.set_deployment_component_resources(
        project, _DEPLOYMENT, _COMPONENT, {"limits_memory": "333Mi"}, sidecar=WAF
    )

    merged = _sidecar_resources(file_handler, project, _DEPLOYMENT, _COMPONENT)

    assert merged[WAF]["limits_memory"] == "333Mi", f"the tuned override did not reach the render: {merged}"
    assert merged[WAF]["requests_memory"] == declared.resources["requests_memory"], (
        f"a field the override never touched should keep the declared default: {merged}"
    )


def test_without_an_override_a_sidecar_renders_what_its_service_declares() -> None:
    pod = _render_pod([WAF])

    declared = next(spec for spec in get_service(ServiceType.WEB_APPLICATION_FIREWALL).sidecars if spec.name == WAF)
    firewall = next(container for container in pod["containers"] if container["name"] == WAF)
    assert firewall["resources"]["requests"]["memory"] == declared.resources["requests_memory"]
    assert firewall["resources"]["limits"]["memory"] == declared.resources["limits_memory"]


def _declared_sidecars() -> list[tuple[str, Any]]:
    """Every sidecar any service in the registry can contribute."""
    return [(spec.name, service) for service in manifest_services() for spec in service.sidecars]


def test_the_registry_declares_the_sidecars_that_exist() -> None:
    """A template without a declaration is a sidecar nothing tunes, so it must not exist."""
    templates = {
        path.name.removeprefix("sidecar-").removesuffix(".yaml.jinja")
        for path in MANIFESTS_DIR.glob("sidecar-*.yaml.jinja")
    }

    assert {name for name, _ in _declared_sidecars()} == templates


@pytest.mark.parametrize(("name", "service"), _declared_sidecars(), ids=lambda value: getattr(value, "name", value))
def test_every_declared_sidecar_is_tunable(name: str, service: Any) -> None:
    """What a new sidecar has to satisfy to be measured and adjusted like the others.

    The container has to carry the sidecar's own name (that is what Prometheus, the VPA
    and the pod watcher address it by), and its resources have to come from
    ``sidecar_resources``: a template with fixed values renders the same thing whatever
    the tuner writes.
    """
    source = (MANIFESTS_DIR / f"sidecar-{name}.yaml.jinja").read_text()

    assert f"- name: {name}\n" in source, f"the container of sidecar {name} is not called {name}"
    assert f"sidecar_resources['{name}']" in source, f"sidecar {name} does not read its resources from the override"
    for field in ("requests_memory", "requests_cpu", "limits_memory", "limits_cpu"):
        assert f"resources.{field}" in source, f"sidecar {name} renders no {field} from its resources"
    assert not re.search(r'(memory|cpu):\s*"\d', source), f"sidecar {name} still holds a fixed resource value"
    assert set(dict(next(spec for spec in service.sidecars if spec.name == name).resources)) == {
        "requests_memory",
        "requests_cpu",
        "limits_memory",
        "limits_cpu",
    }, f"the declaration of sidecar {name} is not a complete set of resources"
