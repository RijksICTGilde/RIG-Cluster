"""Live sandbox: tick a newly added service per component, and see the volume mounted.

The local counterpart (``test_services_component_step_ui.py``) measures the step and the
project file it writes. What only the sandbox can show is the rest of the road: the save
starts a rollout, and the component that got the tick ends up with the volume actually
mounted in its pod.

Needs a running sandbox with this build deployed and E2E_BASE_URL set:

    task test-e2e-sandbox
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest
from tests.e2e.conftest import FORGEJO_VERIFY_SSL, SANDBOX_TEST_USER
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers.edit_modal import EditModalHelper
from tests.e2e.helpers.lifecycle import RUNNABLE_IMAGE, CreatedProject, create_project_with_services
from tests.e2e.helpers.wizard import staat_aan, unique_project_name, veldbesturing

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Generator

    from playwright.sync_api import BrowserContext, Page
    from tests.e2e.helpers.forgejo import ForgejoClient

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.own_project(reason="needs the health-check service on the component"),
]

STORAGE = "persistent-storage"
COMPONENT_STEP = "Componenten"
MOUNT_PATH = "/uploads"
VOLUME_NAME = "uploads"
#: The sandbox answers slower than the local server: a save pushes to git first.
_ACTION_TIMEOUT_MS = 30000
_ROLLOUT_TIMEOUT = 420.0


@pytest.fixture(scope="module")
def project_with_two_components(
    sandbox_context: BrowserContext,
    sandbox_url: str,
    forgejo: ForgejoClient,
) -> Generator[CreatedProject]:
    """A project with a 'frontend' (health-check configured) and a 'worker'."""
    page = sandbox_context.new_page()
    created: CreatedProject | None = None
    try:
        created = create_project_with_services(
            page,
            sandbox_url,
            forgejo,
            unique_project_name(prefix="cmpstap"),
            user_email=SANDBOX_TEST_USER["email"],
            services=["publish-on-web", "health-check"],
            component_name="frontend",
        )
        sandbox_api.add_component(
            sandbox_url,
            created.name,
            created.api_key,
            component_name="worker",
            image=RUNNABLE_IMAGE,
            deployment_names=[created.deployment_name],
            verify_ssl=FORGEJO_VERIFY_SSL,
        )
        logger.info("Project %s has components frontend and worker", created.name)
        yield created
    finally:
        page.close()
        if created is not None:
            sandbox_api.delete_project_via_api(
                sandbox_url,
                created.name,
                created.api_key,
                verify_ssl=FORGEJO_VERIFY_SSL,
            )


def _component(data: dict[str, Any], name: str) -> dict[str, Any]:
    return next(item for item in data["components"] if item["name"] == name)


def _service_names(entries: list[Any]) -> list[str]:
    from opi.services.services import service_entry_name

    return [service_entry_name(entry) or "" for entry in entries]


def _index_of(data: dict[str, Any], name: str) -> int:
    return [item["name"] for item in data["components"]].index(name)


def _open_component_step(modal: EditModalHelper) -> None:
    modal.open_detail_page()
    modal.open_edit_modal("modal-edit-services", "Services beheren")


def _toggle_on_component(page: Page, index: int, *, expect_on: bool) -> None:
    """Click the per-component tick and wait for the step to come back re-rendered."""
    box = page.locator(f"[id='components[{index}]/services-{STORAGE}']").first
    assert staat_aan(box) is expect_on, f"the tick on component {index} is not {expect_on}"
    with page.expect_response(lambda response: "/step/" in response.url, timeout=_ACTION_TIMEOUT_MS):
        box.click()
    page.wait_for_load_state("networkidle")


def _save(modal: EditModalHelper) -> None:
    modal.advance_to_review()
    modal.confirm_review()
    modal.wait_for_progress_complete(timeout=_ROLLOUT_TIMEOUT * 1000)


def _assert_volume_is_mounted(namespace: str) -> None:
    """The rollout gave the worker pod a PVC on the mount path."""
    mounted = cluster.wait_for(
        lambda: any(VOLUME_NAME in name for name in cluster.resource_names("pvc", namespace)),
        timeout=_ROLLOUT_TIMEOUT,
    )
    assert mounted, f"no PVC for the volume in {namespace}: {cluster.resource_names('pvc', namespace)}"

    # The pod is named after its deployment and carries the component name in the middle.
    pods = [name for name in cluster.running_pod_names(namespace, "") if "worker" in name]
    assert pods, f"no running worker pod in {namespace}: {cluster.running_pod_names(namespace, '')}"
    pod = cluster.get_json_strict("get", "pod", pods[0], "-n", namespace)
    paths = [
        mount.get("mountPath")
        for container in pod["spec"]["containers"]
        for mount in container.get("volumeMounts") or []
    ]
    assert MOUNT_PATH in paths, f"the worker pod does not mount the volume: {paths}"


@pytest.mark.timeout(900)
def test_the_tick_reaches_the_pod_and_the_untick_takes_it_away(
    project_with_two_components: CreatedProject,
    sandbox_context: BrowserContext,
    sandbox_url: str,
    forgejo: ForgejoClient,
) -> None:
    """Add storage, tick it on the worker only, follow it to the pod, then untick it.

    One journey rather than two tests: the second half needs exactly the state the first
    half leaves behind, and a project on the shared sandbox is minutes of cluster time.
    """
    project = project_with_two_components
    before = forgejo.get_project_yaml(project.name)
    assert before is not None, f"no project file for {project.name}"
    worker_index = _index_of(before, "worker")

    page: Page = sandbox_context.new_page()
    try:
        modal = EditModalHelper(page, sandbox_url, project.name, action_timeout_ms=_ACTION_TIMEOUT_MS)
        _open_component_step(modal)
        modal.toggle_service(STORAGE)
        modal.submit_step()

        assert COMPONENT_STEP in modal.get_step_labels(), f"steps: {modal.get_step_labels()}"
        _toggle_on_component(page, worker_index, expect_on=False)

        volume = f"components[{worker_index}]/_services-config{{{STORAGE}}}/config"
        veldbesturing(page, f"{volume}[0]/name").first.fill(VOLUME_NAME)
        veldbesturing(page, f"{volume}[0]/mount-path").first.fill(MOUNT_PATH)
        _save(modal)
    finally:
        page.close()

    after = forgejo.get_project_yaml(project.name)
    assert after is not None
    assert STORAGE in _service_names(after["services"]), f"the project did not get the service: {after['services']}"

    worker = _component(after, "worker")["services"]
    entry = next(item for item in worker if isinstance(item, dict) and item.get("reference") == STORAGE)
    assert entry["config"][0]["name"] == VOLUME_NAME, entry
    assert entry["config"][0]["mount-path"] == MOUNT_PATH, entry

    frontend = _component(after, "frontend")
    assert STORAGE not in _service_names(frontend["services"]), "the service landed on the frontend as well"
    assert frontend["services"] == _component(before, "frontend")["services"], (
        "the services of the untouched component changed"
    )

    if not cluster.kubectl_available():
        pytest.skip("kubectl cannot reach a cluster - the pod check needs the sandbox host")
    _assert_volume_is_mounted(f"rig-{project.name}")

    # And back: unticking it on the worker takes it off that component, while the project
    # keeps the service itself.
    page = sandbox_context.new_page()
    try:
        modal = EditModalHelper(page, sandbox_url, project.name, action_timeout_ms=_ACTION_TIMEOUT_MS)
        _open_component_step(modal)
        modal.submit_step()
        _toggle_on_component(page, worker_index, expect_on=True)
        _save(modal)
    finally:
        page.close()

    unticked = forgejo.get_project_yaml(project.name)
    assert unticked is not None
    assert STORAGE not in _service_names(_component(unticked, "worker")["services"]), (
        f"the service is still on the worker: {_component(unticked, 'worker')['services']}"
    )
    assert STORAGE in _service_names(unticked["services"]), "the project lost the service itself"
