"""RC-629 on the sandbox: the high-availability switch per deployment.

One project with three components -- two that can have a second pod and one with a
persistent volume -- plus a second project without the service, so the acceptance covers
both sides of the switch in one walk: the form offers it exactly once and only where the
project selected the service, turning it on gives every component that can two pods and a
PodDisruptionBudget, the component with the volume stays on one with ``Recreate``, and the
deployment page says both. Then the API: reading the switch, an own count that wins, the
refusal on an own 2 next to a volume, and switching off again.

The sandbox is a single kind node, so the pods land on the same node: this measures that
the manifest carries the fields and that the pods really start. That they SPREAD is held by
the golden manifest (``tests/golden/manifests/deployment-high-availability.golden.yaml``).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from tests.e2e.conftest import FORGEJO_VERIFY_SSL
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers.edit_modal import EditModalHelper
from tests.e2e.helpers.lifecycle import RUNNABLE_IMAGE, create_project_with_services

if TYPE_CHECKING:
    from playwright.sync_api import Page
    from tests.e2e.helpers.forgejo import ForgejoClient

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.own_project(reason="the walk switches a whole deployment to two instances and back"),
]

_USER_EMAIL = os.environ.get("E2E_SANDBOX_USER", "admin@sandbox.rijksapp.dev")
_API_VERIFY_SSL = FORGEJO_VERIFY_SSL

#: web and worker can have a second pod, data cannot: it carries a persistent volume.
_WEB, _WORKER, _DATA = "web", "worker", "data"

#: The path the switch posts under, with the virtualized ``services`` segment the form uses.
_SWITCH_FIELD = "deployments[{index}]/_services-config{{high-availability}}/config/enabled"


def _switch_hosts(page: Page, field: str) -> int:
    """How many switch FIELDS the page carries, counted in the light DOM.

    Not through a Playwright locator: its CSS engine pierces the open shadow roots of the
    NLDD field, and the name sits on the host, on the inner component and on the real
    input, so one field counts as three.
    """
    return int(page.evaluate('(name) => document.querySelectorAll(`[name="${name}"]`).length', field))


def _tick(page: Page, field: str) -> None:
    """Tick the switch, on the real ``<input>`` inside the NLDD field.

    Playwright's CSS engine reaches it through the shadow root, so this is a real click on
    a real checkbox rather than one on the wrapper.
    """
    page.locator(f"input[type=checkbox][name='{field}']").first.check()


def _deployment_config_path(project: str, deployment: str) -> str:
    return f"/api/v2/projects/{project}/services/high-availability/config/deployment/{deployment}"


def _component_config_path(project: str, deployment: str, component: str) -> str:
    return f"{_deployment_config_path(project, deployment)}/component/{component}"


def _run_to_completion(sandbox_url: str, api_key: str, method: str, path: str, body: dict, *, what: str) -> None:
    task_id = sandbox_api.start_task(sandbox_url, method, path, api_key, body, verify_ssl=_API_VERIFY_SSL)
    state, reason = sandbox_api.task_outcome(sandbox_url, task_id, api_key, verify_ssl=_API_VERIFY_SSL, timeout=900)
    assert state in ("completed", "superseded"), f"{what} failed: {reason}"


def _refused(sandbox_url: str, api_key: str, method: str, path: str, body: dict) -> str:
    """Fire a write that must be refused, and return what the API said."""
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


def _read_config(sandbox_url: str, api_key: str, path: str) -> dict[str, Any]:
    base = sandbox_url.rstrip("/")
    with httpx.Client(verify=_API_VERIFY_SSL, timeout=30.0) as client:
        response = client.get(f"{base}{path}", headers={"X-API-Key": api_key})
    assert response.status_code == 200, f"reading the config failed: {response.status_code} {response.text}"
    return response.json()


def _replicas(namespace: str, name: str) -> int:
    return int(cluster.get_json_strict("get", "deployment", name, "-n", namespace)["spec"]["replicas"])


def _strategy(namespace: str, name: str) -> str:
    return str(cluster.get_json_strict("get", "deployment", name, "-n", namespace)["spec"]["strategy"]["type"])


def _pdb_names(namespace: str) -> list[str]:
    """A STRICT read: a kubectl that could not read must not read as "it is gone"."""
    items = cluster.get_json_strict("get", "poddisruptionbudget", "-n", namespace).get("items") or []
    return [item["metadata"]["name"] for item in items]


def _switch_in_the_file(forgejo: ForgejoClient, project: str, deployment: str) -> Any:
    data = forgejo.get_project_yaml(project) or {}
    for dep in data.get("deployments") or []:
        if dep.get("name") != deployment:
            continue
        for entry in dep.get("services") or []:
            # Both shapes a service entry takes in a project file: the bare name, and the
            # uniform record, whose key is ``reference`` and not ``name``.
            name = entry if isinstance(entry, str) else entry.get("reference") or entry.get("name")
            if name == "high-availability":
                config = {} if isinstance(entry, str) else entry.get("config") or {}
                return config.get("enabled")
    return None


def _deployment_page_text(page: Page, sandbox_url: str, project: str, deployment: str) -> str:
    page.goto(
        f"{sandbox_url.rstrip('/')}/projects/{project}/deployments/{deployment}",
        wait_until="networkidle",
        timeout=60_000,
    )
    return page.text_content("body") or ""


def _add_component(
    sandbox_url: str, api_key: str, project: str, deployment: str, name: str, services: list[str]
) -> None:
    """Add one component to the project and to this deployment.

    ``services`` are bare names: per-service config is a write of its own (see the mount
    below), which is what the endpoint asks for.
    """
    _run_to_completion(
        sandbox_url,
        api_key,
        "POST",
        f"/api/v2/projects/{project}/components",
        {
            "name": name,
            "type": "single",
            "image": RUNNABLE_IMAGE,
            "deployment_names": [deployment],
            "services": services,
        },
        what=f"adding component {name}",
    )


def _add_persistent_mount(sandbox_url: str, api_key: str, project: str, component: str) -> None:
    """Give one component a persistent volume, so it cannot have a second pod.

    Selected on the project HERE and not in the wizard: ticking persistent-storage there
    hands a volume to the wizard's own component as well, and then two of the three cannot
    have a second pod.
    """
    _run_to_completion(
        sandbox_url,
        api_key,
        "POST",
        f"/api/v2/projects/{project}/services",
        {"service": "persistent-storage", "components": [component]},
        what="selecting persistent-storage",
    )
    _run_to_completion(
        sandbox_url,
        api_key,
        "PATCH",
        f"/api/v2/projects/{project}/services/persistent-storage/config/component/{component}",
        {"add": [{"name": "data", "size": "1Gi", "mount-path": "/data"}]},
        what=f"a persistent volume on {component}",
    )


def _unique(deployment: str, component: str) -> str:
    from opi.utils.naming import generate_unique_name

    return generate_unique_name(deployment, component)


def _step_the_form_offers_the_switch(
    page: Page, sandbox_url: str, project: str, index: int, plain_project: str
) -> None:
    """The switch stands in Deployment bewerken once, and only where the service is selected."""
    field = _SWITCH_FIELD.format(index=index)
    modal = EditModalHelper(page, sandbox_url, project)
    modal.open_detail_page()
    modal.open_edit_modal(f"modal-edit-deployment-{index}", "Deployment bewerken")
    assert _switch_hosts(page, field) == 1, (
        f"the deployment form does not offer the switch exactly once (expected field: {field})"
    )
    _tick(page, field)
    modal.submit_step_expect_progress()
    modal.wait_for_progress_complete(timeout=900_000)

    plain_modal = EditModalHelper(page, sandbox_url, plain_project)
    plain_modal.open_detail_page()
    plain_modal.open_edit_modal("modal-edit-deployment-0", "Deployment bewerken")
    assert page.locator("nldd-checkbox-field[name*='high-availability']").count() == 0, (
        "a project without the service is offered the switch anyway"
    )
    plain_modal.close_modal()


def _step_the_cluster_follows(namespace: str, deployment: str) -> None:
    """Two pods and a budget for what can, one pod with Recreate for what cannot."""
    for component in (_WEB, _WORKER):
        name = _unique(deployment, component)
        assert cluster.wait_for(lambda n=name: _replicas(namespace, n) == 2, timeout=600), (
            f"{component} did not go to two replicas: {_replicas(namespace, name)}"
        )
        assert f"{name}-pdb" in _pdb_names(namespace), f"{component} has no PodDisruptionBudget"
        assert cluster.wait_for(lambda n=name: len(cluster.running_pod_names(namespace, n)) >= 2, timeout=600), (
            f"the second pod of {component} never came up"
        )
    data_name = _unique(deployment, _DATA)
    assert _replicas(namespace, data_name) == 1, "the component with a volume got a second pod"
    assert _strategy(namespace, data_name) == "Recreate", "the component with a volume lost Recreate"
    assert f"{data_name}-pdb" not in _pdb_names(namespace), "a budget on a single pod"


def _step_the_page_says_both(page: Page, sandbox_url: str, project: str, deployment: str) -> None:
    """The HA tag, and the instance card that says why one component stays on one."""
    text = _deployment_page_text(page, sandbox_url, project, deployment)
    assert "Instanties" in text, "the deployment page does not show the instance block"
    # On the ATTRIBUTE of the cell: an NLDD table cell carries its text there and renders it
    # in its shadow root, so the body text of the page holds none of the rows.
    assert page.locator("nldd-text-cell[text*='een pod tegelijk']").count() >= 1, (
        "the instance card does not say why the component with a volume stays on one"
    )
    assert page.locator("nldd-text-cell[text='deployment']").count() >= 1, (
        "the instance card does not name the deployment as the source of a count"
    )
    # The tag stands on the deployment CARD, which lives on the project page and loads as a
    # fragment of its own. Measured as an element: "HA" as a piece of text would also match
    # a word that happens to contain it.
    page.goto(f"{sandbox_url.rstrip('/')}/projects/{project}/details", wait_until="networkidle", timeout=60_000)
    page.locator("[text='HA'], [label='HA']").first.wait_for(state="attached", timeout=120_000)


def _step_the_api(sandbox_url: str, api_key: str, project: str, deployment: str, namespace: str) -> None:
    """Reading the switch, an own count that wins, and the refusal on an own 2 next to a volume."""
    config = _read_config(sandbox_url, api_key, f"/api/v2/projects/{project}/services/high-availability/config")
    assert '"enabled": true' in json.dumps(config), f"the config read does not carry the switch: {config}"

    _run_to_completion(
        sandbox_url,
        api_key,
        "PUT",
        _component_config_path(project, deployment, _WEB),
        {"instances": 1},
        what="an own count of 1 on web",
    )
    web_name = _unique(deployment, _WEB)
    assert cluster.wait_for(lambda: _replicas(namespace, web_name) == 1, timeout=600), (
        "an own count of 1 did not win over the switch"
    )

    refusal = _refused(
        sandbox_url, api_key, "PUT", _component_config_path(project, deployment, _DATA), {"instances": 2}
    )
    assert "verdraagt geen tweede pod" in refusal, f"the refusal does not name both reasons: {refusal}"


def _step_switching_off(sandbox_url: str, api_key: str, project: str, deployment: str, namespace: str) -> None:
    """A component that followed the switch goes back to one, and loses its budget."""
    _run_to_completion(
        sandbox_url,
        api_key,
        "DELETE",
        _deployment_config_path(project, deployment),
        {},
        what="switching high availability off",
    )
    worker_name = _unique(deployment, _WORKER)
    assert cluster.wait_for(lambda: _replicas(namespace, worker_name) == 1, timeout=600), (
        "worker did not go back to one instance"
    )
    assert cluster.wait_for(lambda: f"{worker_name}-pdb" not in _pdb_names(namespace), timeout=600), (
        "the PodDisruptionBudget of worker was not pruned"
    )


@pytest.mark.timeout(3600)
def test_the_switch_per_deployment(sandbox_page: Page, sandbox_url: str, forgejo: ForgejoClient) -> None:
    """The acceptance walk of the plan, over one project with three components."""
    page = sandbox_page
    created = create_project_with_services(
        page,
        sandbox_url,
        forgejo,
        "rc629ha",
        user_email=_USER_EMAIL,
        services=["high-availability"],
        component_name=_WEB,
        create_timeout=900.0,
    )
    plain = create_project_with_services(
        page, sandbox_url, forgejo, "rc629plain", user_email=_USER_EMAIL, services=[], create_timeout=900.0
    )
    project, api_key = created.name, created.api_key
    try:
        deployment = forgejo.get_first_deployment_name(project)
        namespace = f"rig-{project}"
        _add_component(sandbox_url, api_key, project, deployment, _WORKER, [])
        _add_component(sandbox_url, api_key, project, deployment, _DATA, [])
        _add_persistent_mount(sandbox_url, api_key, project, _DATA)
        if not cluster.kubectl_available():
            pytest.skip("kubectl cannot reach a cluster, so the manifest cannot be measured")

        index = next(
            i
            for i, dep in enumerate((forgejo.get_project_yaml(project) or {}).get("deployments") or [])
            if dep.get("name") == deployment
        )
        _step_the_form_offers_the_switch(page, sandbox_url, project, index, plain.name)
        assert _switch_in_the_file(forgejo, project, deployment) is True, "the switch is not in the project file"
        _step_the_cluster_follows(namespace, deployment)
        _step_the_page_says_both(page, sandbox_url, project, deployment)
        _step_the_api(sandbox_url, api_key, project, deployment, namespace)
        _step_switching_off(sandbox_url, api_key, project, deployment, namespace)
    finally:
        for name, key in ((created.name, created.api_key), (plain.name, plain.api_key)):
            with contextlib.suppress(Exception):
                sandbox_api.delete_project_via_api(sandbox_url, name, key, verify_ssl=_API_VERIFY_SSL)
