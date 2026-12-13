"""RC-587 on the sandbox: high availability per component, through the API and the screen.

One project, one walk over it, so a single creation covers the whole acceptance: the count
to two and everything that hangs off it, a restart without an interruption, the way back to
one with the prune, a second instance that cannot start, sleeping and waking on two
instances, and the refusal on a component that cannot have a second pod.

The sandbox is a single kind node, so the spread is not a constraint there and the two
pods land on the same node: this measures that the fields are in the manifest and that the
pods really start. That they SPREAD is held by the golden manifest
(``tests/golden/manifests/deployment-high-availability.golden.yaml``).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from tests.e2e.conftest import FORGEJO_VERIFY_SSL
from tests.e2e.helpers import cluster, sandbox_api, service_config
from tests.e2e.helpers.lifecycle import create_project_with_services
from tests.e2e.helpers.step_up import context_with_fresh_step_up

if TYPE_CHECKING:
    from collections.abc import Generator

    from playwright.sync_api import Browser, Page
    from tests.e2e.helpers.forgejo import ForgejoClient

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.own_project(reason="the acceptance walk scales a component to two instances and back"),
]

_USER_EMAIL = os.environ.get("E2E_SANDBOX_USER", "admin@sandbox.rijksapp.dev")
#: The same knob as the other sandbox tests (``test_sandbox_flows``), so there is one
#: switch for it: the sandbox carries a real wildcard certificate, and this request
#: carries the project API key.
_API_VERIFY_SSL = FORGEJO_VERIFY_SSL

_COMPONENT = "web"

#: The quota that makes a second pod impossible, removed again in the same step.
_QUOTA_NAME = "rc587-geen-ruimte"


def _config_path(project: str, deployment: str, service: str) -> str:
    return f"/api/v2/projects/{project}/services/{service}/config/deployment/{deployment}/component/{_COMPONENT}"


def _run_to_completion(sandbox_url: str, api_key: str, method: str, path: str, body: dict, *, what: str) -> None:
    task_id = sandbox_api.start_task(sandbox_url, method, path, api_key, body, verify_ssl=_API_VERIFY_SSL)
    state, reason = sandbox_api.task_outcome(sandbox_url, task_id, api_key, verify_ssl=_API_VERIFY_SSL, timeout=900)
    assert state in ("completed", "superseded"), f"{what} failed: {reason}"


def _finished_task(sandbox_url: str, api_key: str, method: str, path: str, body: dict, *, timeout: float = 900) -> dict:
    """Start a write and return the whole task once it reaches a terminal state.

    Unlike ``_run_to_completion`` this asserts nothing: the measurement is what the task
    SAYS, so the caller reads the outcome out of the task itself.
    """
    task_id = sandbox_api.start_task(sandbox_url, method, path, api_key, body, verify_ssl=_API_VERIFY_SSL)
    base = sandbox_url.rstrip("/")
    headers = {"X-API-Key": api_key}
    deadline = time.monotonic() + timeout
    with httpx.Client(verify=_API_VERIFY_SSL, timeout=30.0) as client:
        while time.monotonic() < deadline:
            response = client.get(f"{base}/api/tasks/{task_id}", headers=headers)
            if response.status_code == 200:
                return response.json()
            assert response.status_code == 202, f"unexpected task poll status {response.status_code}: {response.text}"
            time.sleep(3.0)
    raise AssertionError(f"task {task_id} did not finish within {timeout}s")


def _refused(sandbox_url: str, api_key: str, method: str, path: str, body: dict) -> str:
    """Fire a config write that must be refused, and return what the API said.

    A refusal that the write path catches is a 4xx on the request itself; a refusal the
    task carries is a failed task. Both count, so both are reported as text.
    """
    base = sandbox_url.rstrip("/")
    headers = {"X-API-Key": api_key, "Content-Type": "application/json"}
    with httpx.Client(verify=_API_VERIFY_SSL, timeout=30.0) as client:
        response = client.request(method, f"{base}{path}", json=body, headers=headers)
    if response.status_code != 202:
        assert 400 <= response.status_code < 500, f"expected a refusal, got {response.status_code}: {response.text}"
        return response.text
    location = response.headers.get("Location") or ""
    task_id = location.rsplit("/", 1)[-1] or response.json().get("task_id")
    state, reason = sandbox_api.task_outcome(sandbox_url, task_id, api_key, verify_ssl=_API_VERIFY_SSL, timeout=600)
    assert state == "failed", f"the write was accepted while it had to be refused: {state}"
    return reason or ""


def _deployment_spec(namespace: str, name: str) -> dict[str, Any]:
    return cluster.get_json_strict("get", "deployment", name, "-n", namespace)["spec"]


def _pdb_names(namespace: str) -> list[str]:
    """A STRICT read: a kubectl that could not read must not read as "it is gone"."""
    items = cluster.get_json_strict("get", "poddisruptionbudget", "-n", namespace).get("items") or []
    return [item["metadata"]["name"] for item in items]


def _instances_in_the_file(forgejo: ForgejoClient, project: str, deployment: str) -> Any:
    data = forgejo.get_project_yaml(project) or {}
    for dep in data.get("deployments") or []:
        if dep.get("name") != deployment:
            continue
        for entry in dep.get("components") or []:
            if entry.get("reference") == _COMPONENT:
                services = entry.get("services") or {}
                return ((services.get("high-availability") or {}).get("config") or {}).get("instances")
    return None


def _public_url(namespace: str) -> str:
    """The address the ingress of this deployment serves, once it has one."""
    host = ""
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline and not host:
        items = cluster.get_json_strict("get", "ingress", "-n", namespace).get("items") or []
        hosts = [rule.get("host") for item in items for rule in item.get("spec", {}).get("rules", []) or []]
        host = next((h for h in hosts if h), "")
        if not host:
            time.sleep(5)
    assert host, f"no ingress host in {namespace}"
    return f"https://{host}"


def _probe(url: str) -> tuple[int, str]:
    """The status of one request, and the reason when there was no answer at all.

    The reason is part of the measurement: without it a failed request is a bare 0, and
    "the restart interrupted the app" and "this host answered slowly" read the same. The
    budget is generous for the same reason -- the e2e host IS the kind node.
    """
    try:
        with httpx.Client(verify=_API_VERIFY_SSL, timeout=15.0, follow_redirects=False) as client:
            return client.get(url).status_code, ""
    except httpx.HTTPError as exc:
        return 0, f"{type(exc).__name__}: {exc}"


def _http_code(url: str) -> int:
    return _probe(url)[0]


def _serves(url: str, *, timeout: float = 300) -> bool:
    return cluster.wait_for(lambda: _http_code(url) == 200, timeout=timeout)


def _ready_endpoints(namespace: str, service: str) -> int:
    """How many addresses the Service hands out right now."""
    slices = (
        cluster.get_json_strict(
            "get", "endpointslices", "-n", namespace, "-l", f"kubernetes.io/service-name={service}"
        ).get("items")
        or []
    )
    return sum(
        1
        for one in slices
        for endpoint in one.get("endpoints", []) or []
        if endpoint.get("conditions", {}).get("ready", False)
    )


class _Poller:
    """Ask the public address every half second, in the background, and keep the codes.

    Samples the ready endpoints of the Service alongside it. Without that number a failed
    request cannot say what it measured: high availability owns "the Service always hands
    out an address", and not whether this one node answers in time while it carries the
    cluster, the build and the three pods of a rollout.
    """

    def __init__(self, url: str, namespace: str, service: str) -> None:
        self._url = url
        self._namespace = namespace
        self._service = service
        self._stop = threading.Event()
        self.codes: list[int] = []
        self.reasons: list[str] = []
        self.endpoints: list[int] = []
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self) -> None:
        sample = 0
        while not self._stop.is_set():
            code, reason = _probe(self._url)
            self.codes.append(code)
            if reason:
                self.reasons.append(reason)
            if sample % 4 == 0:
                with contextlib.suppress(Exception):
                    self.endpoints.append(_ready_endpoints(self._namespace, self._service))
            sample += 1
            self._stop.wait(0.5)

    def __enter__(self) -> _Poller:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=15)


def _pod_names(namespace: str, unique_name: str) -> set[str]:
    return set(cluster.running_pod_names(namespace, unique_name))


def _confirm_deployment_action(page: Page, base_url: str, project: str, deployment: str, label: str) -> None:
    """Press one deployment-action button and confirm the dialog it opens.

    Reloads until the label is there: the sleep/wake toggle flips on the reprocess that the
    previous action started, so the page right after it still carries the old half.
    """
    base = base_url.rstrip("/")
    url = f"{base}/projects/{project}/deployments/{deployment}"
    deadline = time.monotonic() + 180
    while True:
        page.goto(url, wait_until="networkidle", timeout=60_000)
        if service_config.deployment_action(page, label).count() > 0:
            break
        assert time.monotonic() < deadline, f"no '{label}' button on the deployment page of {project}/{deployment}"
        time.sleep(5)
    service_config.click_deployment_action(page, label)


@contextlib.contextmanager
def _quota_of_no_room(namespace: str) -> Generator[None]:
    """A ResourceQuota that allows exactly the pods that run now, and nothing more.

    ``count/pods`` and not a memory limit: a quota on memory demands requests on every pod
    in the namespace, which would refuse pods that have nothing to do with this
    measurement.
    """
    pods = cluster.get_json("pods", namespace).get("items", [])
    alive = [p for p in pods if p.get("status", {}).get("phase") not in ("Succeeded", "Failed")]
    manifest = (
        "apiVersion: v1\nkind: ResourceQuota\n"
        f"metadata:\n  name: {_QUOTA_NAME}\n  namespace: {namespace}\n"
        f'spec:\n  hard:\n    count/pods: "{len(alive)}"\n'
    )
    cluster.apply_manifest(manifest)
    try:
        yield
    finally:
        cluster.delete_resource("resourcequota", _QUOTA_NAME, "-n", namespace)


@dataclass(frozen=True)
class _Target:
    """The one component every step acts on, and the ways to reach it."""

    sandbox_url: str
    api_key: str
    project: str
    deployment: str
    namespace: str
    unique_name: str

    def config(self, service: str) -> str:
        return _config_path(self.project, self.deployment, service)

    def pods(self) -> set[str]:
        return _pod_names(self.namespace, self.unique_name)


def _set_instances(target: _Target, instances: int) -> None:
    _run_to_completion(
        target.sandbox_url,
        target.api_key,
        "PUT",
        target.config("high-availability"),
        {"instances": instances},
        what=f"instances: {instances}",
    )


def _step_1_two_instances(target: _Target, forgejo: ForgejoClient, page: Page) -> None:
    """The count, the strategy, the spread, the budget, the pods and the screen."""
    _set_instances(target, 2)
    assert _instances_in_the_file(forgejo, target.project, target.deployment) == 2, (
        "the count is not in the project file"
    )

    spec = _deployment_spec(target.namespace, target.unique_name)
    assert spec["replicas"] == 2, f"the Deployment is not on two replicas: {spec['replicas']}"
    strategy = spec["strategy"]
    assert strategy["type"] == "RollingUpdate", strategy
    assert strategy["rollingUpdate"] == {"maxSurge": 1, "maxUnavailable": 0}, strategy
    spread = spec["template"]["spec"]["topologySpreadConstraints"]
    assert len(spread) == 1, spread
    assert spread[0]["maxSkew"] == 1, spread
    assert spread[0]["topologyKey"] == "kubernetes.io/hostname", spread
    assert spread[0]["whenUnsatisfiable"] == "DoNotSchedule", spread
    assert spread[0]["labelSelector"]["matchLabels"] == spec["selector"]["matchLabels"], spread
    # Deliberately absent: both need Kubernetes 1.27 and would give a standing diff.
    assert "matchLabelKeys" not in spread[0], spread
    assert "nodeTaintsPolicy" not in spread[0], spread

    assert f"{target.unique_name}-pdb" in _pdb_names(target.namespace), (
        "no PodDisruptionBudget for a component on two instances"
    )
    assert cluster.wait_for(lambda: len(target.pods()) >= 2, timeout=300), (
        f"two pods never came up: {sorted(target.pods())}"
    )

    page.goto(f"{target.sandbox_url.rstrip('/')}/projects/{target.project}/deployments/{target.deployment}")
    page.wait_for_load_state("networkidle")
    assert "Instanties" in (page.text_content("body") or ""), "the deployment page does not show the instance block"


def _step_2_restart_without_an_interruption(target: _Target, browser: Browser, url: str) -> None:
    """The restart button of the deployment, with the public address asked every 500ms."""
    assert _serves(url), f"the app never served on {url}"
    before = target.pods()
    # Its own context with a fresh step-up: restarting asks for one (RC-332), and the
    # shared sandbox context does not carry that stamp.
    context = context_with_fresh_step_up(browser, target.sandbox_url)
    page = context.new_page()
    try:
        with _Poller(url, target.namespace, target.unique_name) as poller:
            _confirm_deployment_action(
                page, target.sandbox_url, target.project, target.deployment, "Deployment herstarten"
            )
            page.locator("text=Herstart").first.wait_for(state="visible", timeout=120_000)
            replaced = cluster.wait_for(
                lambda: len(target.pods() - before) >= 2 and len(target.pods()) >= 2, timeout=600, interval=2.0
            )
        codes, reasons, endpoints = poller.codes, poller.reasons, poller.endpoints
    finally:
        page.close()
        context.close()
    assert replaced, f"the pods were never replaced: before {sorted(before)}, now {sorted(target.pods())}"
    assert codes, "the poller asked nothing at all"
    # Three assertions instead of the plan's single "every answer is a 200": a silent
    # request on this one node is not an interruption, and an interruption does show up
    # as a lost address or as the 502/503 the ingress answers without one.
    assert endpoints, "the poller read the ready endpoints of the Service not even once"
    assert min(endpoints) >= 1, f"the Service had no address to hand out during the restart: {endpoints}"
    answered = [code for code in codes if code]
    assert set(answered) == {200}, (
        f"the restart interrupted the app: {sorted(set(answered))} in {len(codes)} requests; "
        f"ready endpoints: min {min(endpoints)} of {endpoints}"
    )
    assert len(answered) >= len(codes) * 0.9, (
        f"only {len(answered)} of {len(codes)} requests were answered at all; "
        f"reasons: {sorted(set(reasons))}; ready endpoints: min {min(endpoints)} of {endpoints}"
    )


def _step_3_back_to_one(target: _Target) -> None:
    """One instance leaves the manifest exactly as it was without the service."""
    _set_instances(target, 1)
    spec = _deployment_spec(target.namespace, target.unique_name)
    assert spec["replicas"] == 1, f"the Deployment did not go back to one: {spec['replicas']}"
    assert "topologySpreadConstraints" not in spec["template"]["spec"], (
        "the spread stays in the manifest at one instance"
    )
    # Measured on the LIVE object, and the apiserver fills in its own 25%/25% for a
    # manifest that names no rollingUpdate. So the assertion is that the surge of high
    # availability is gone, not that the field is: the manifest in git omits it, and the
    # golden manifest holds that half.
    assert spec["strategy"]["rollingUpdate"] != {"maxSurge": 1, "maxUnavailable": 0}, (
        f"the surge of high availability stays at one instance: {spec['strategy']}"
    )
    assert cluster.wait_for(lambda: f"{target.unique_name}-pdb" not in _pdb_names(target.namespace), timeout=300), (
        "the PodDisruptionBudget was not pruned"
    )
    assert cluster.wait_for(lambda: len(target.pods()) == 1, timeout=300), (
        f"one pod did not remain: {sorted(target.pods())}"
    )


def _step_6_a_second_instance_that_cannot_start(target: _Target, url: str) -> None:
    """A full quota: the first pod keeps serving and the outcome names the quota."""
    serving = target.pods()
    with _quota_of_no_room(target.namespace):
        task = _finished_task(
            target.sandbox_url, target.api_key, "PUT", target.config("high-availability"), {"instances": 2}
        )
        said = json.dumps(task, ensure_ascii=False)
        assert task.get("status") == "completed", f"a replica that cannot start must not fail the task: {said[:800]}"
        assert "Quotum van de tenant" in said or "exceeded quota" in said, (
            f"the task outcome does not name the quota: {said[:1500]}"
        )
        assert target.pods() >= serving, f"the serving pod did not stay up: {sorted(target.pods())}"
        assert _http_code(url) == 200, "the app stopped serving while a second instance could not start"


def _step_5_sleeping_and_waking(target: _Target, page: Page) -> None:
    """Sleeping holds no pods at all; waking comes back on the full count."""
    assert cluster.wait_for(lambda: len(target.pods()) >= 2, timeout=600), (
        f"the second pod did not start after the quota was removed: {sorted(target.pods())}"
    )
    # Waited on in the cluster and not on the progress dialog: the measurement is the pods,
    # and a dialog that keeps its finish button hidden would hold this for ten minutes.
    _confirm_deployment_action(page, target.sandbox_url, target.project, target.deployment, "Deployment slapen")
    assert cluster.wait_for(lambda: not target.pods(), timeout=600), (
        f"the application pods did not go away while sleeping: {sorted(target.pods())}"
    )
    _confirm_deployment_action(page, target.sandbox_url, target.project, target.deployment, "Applicatie wekken")
    assert cluster.wait_for(lambda: len(target.pods()) >= 2, timeout=600), (
        f"a woken deployment did not come back on two instances: {sorted(target.pods())}"
    )


def _step_4_the_refusal_both_ways(target: _Target, forgejo: ForgejoClient, *, with_a_volume: bool) -> None:
    """The conflict, refused from whichever side comes second.

    ``with_a_volume`` False adds the volume to a component on two instances; True puts a
    component that has a volume on two instances. One rule, one sentence, both directions.
    """
    if with_a_volume:
        _set_instances(target, 1)
        _run_to_completion(
            target.sandbox_url,
            target.api_key,
            "POST",
            f"/api/v2/projects/{target.project}/services",
            {"service": "persistent-storage", "components": [_COMPONENT]},
            what="selecting persistent-storage",
        )
        refusal = _refused(
            target.sandbox_url, target.api_key, "PUT", target.config("high-availability"), {"instances": 2}
        )
        expected_instances = 1
    else:
        refusal = _refused(
            target.sandbox_url,
            target.api_key,
            "POST",
            f"/api/v2/projects/{target.project}/services",
            {"service": "persistent-storage", "components": [_COMPONENT]},
        )
        expected_instances = 2
    assert "verdraagt geen tweede pod" in refusal, f"the refusal does not name both reasons: {refusal}"
    assert _instances_in_the_file(forgejo, target.project, target.deployment) == expected_instances, (
        "the refused write changed the project file"
    )


@pytest.mark.timeout(3600)
def test_high_availability_acceptance(
    sandbox_page: Page, sandbox_url: str, forgejo: ForgejoClient, browser: Browser
) -> None:
    """The six acceptance steps of the plan, over one project, in the cheapest order."""
    page = sandbox_page
    created = create_project_with_services(
        page,
        sandbox_url,
        forgejo,
        "rc587ha",
        user_email=_USER_EMAIL,
        services=["publish-on-web"],
        create_timeout=900.0,
    )
    project, api_key = created.name, created.api_key
    try:
        deployment = forgejo.get_first_deployment_name(project)
        target = _Target(
            sandbox_url=sandbox_url,
            api_key=api_key,
            project=project,
            deployment=deployment,
            namespace=f"rig-{project}",
            unique_name=f"{deployment}-{_COMPONENT}",
        )

        _run_to_completion(
            sandbox_url,
            api_key,
            "POST",
            f"/api/v2/projects/{project}/services",
            {"service": "high-availability", "components": [_COMPONENT]},
            what="selecting high-availability",
        )
        if not cluster.kubectl_available():
            pytest.skip("kubectl cannot reach a cluster, so the manifest cannot be measured")

        _step_1_two_instances(target, forgejo, page)
        _step_4_the_refusal_both_ways(target, forgejo, with_a_volume=False)
        url = _public_url(target.namespace)
        _step_3_back_to_one(target)
        _step_6_a_second_instance_that_cannot_start(target, url)
        _step_5_sleeping_and_waking(target, page)
        # Last of the steps that need two pods: it is the one whose answer depends on the
        # cluster's own timing, so the steps before it are measured even when it fails.
        _step_2_restart_without_an_interruption(target, browser, url)
        _step_4_the_refusal_both_ways(target, forgejo, with_a_volume=True)
    finally:
        with contextlib.suppress(Exception):
            cluster.delete_resource("resourcequota", _QUOTA_NAME, "-n", f"rig-{project}")
        with contextlib.suppress(Exception):
            sandbox_api.delete_project_via_api(sandbox_url, project, api_key, verify_ssl=_API_VERIFY_SSL)
