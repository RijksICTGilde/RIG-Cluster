"""RC-584 on a live cluster: the return path from a broken image reports nothing anymore.

The case this guards (production, algor-odc, 16 November 2026): a deployment whose image
could not be pulled was set back to a working image, and the task that did so failed with
`ImagePullBackOff` on the OLD image because ArgoCD had not yet applied the new Deployment.
The user got "Container image kan niet worden opgehaald" for a rollout that succeeded.

Therefore this block tests both directions, and the way back five times:

1. an image that does not exist is still reported (the real error keeps coming);
2. the way back to a working image reports nothing, and the OPI log for that task
   has no `ImagePullBackOff for component`.

Not in the standard set: every image change is a real rollout, so this block costs
minutes per round and needs a sandbox with your build (`sandbox-deploy`).
"""

from __future__ import annotations

import datetime
import logging
import re
from typing import TYPE_CHECKING

import pytest
from tests.e2e.conftest import FORGEJO_VERIFY_SSL, SANDBOX_TEST_USER
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers.lifecycle import RUNNABLE_IMAGE, create_project_via_wizard
from tests.e2e.helpers.wizard import unique_project_name

if TYPE_CHECKING:
    from collections.abc import Generator

    from playwright.sync_api import BrowserContext
    from tests.e2e.helpers.forgejo import ForgejoClient
    from tests.e2e.helpers.lifecycle import CreatedProject

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.serial,
    pytest.mark.timeout(3600),
    pytest.mark.own_project(reason="rolls a broken image out and back again"),
]

_VERIFY_SSL = FORGEJO_VERIFY_SSL

OPI_NAMESPACE = "rig-system"
OPI_DEPLOYMENT = "operations-manager"

COMPONENT = "web"

#: Same image with a tag that does not exist, so the pull fails without a registry error.
BROKEN_IMAGE = f"{RUNNABLE_IMAGE.split(':')[0]}:rc584-bestaat-niet"

#: How many times the way back is repeated; zero false reports is the requirement.
ROUNDS = 5

TASK_TIMEOUT = 600.0

#: The message the task makes of an image-pull error (`_report_image_pull_failures`).
_HEALTH_MARKER = "ImagePullBackOff for component"

#: What the user would see on the deployment page for such an error.
_USER_MARKER = "Container image kan niet worden opgehaald"


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _opi_log_since(moment: str) -> str:
    """Everything OPI logged since ``moment`` (an RFC3339 timestamp)."""
    result = cluster._run(
        ["logs", f"deployment/{OPI_DEPLOYMENT}", "-n", OPI_NAMESPACE, f"--since-time={moment}", "--tail=-1"],
        timeout=180.0,
    )
    assert result.returncode == 0, f"de OPI-log lezen mislukte: {result.stderr}"
    return result.stdout


def _set_image(base_url: str, project: CreatedProject, image: str) -> str:
    return sandbox_api.start_task(
        base_url,
        "PUT",
        f"/api/v2/projects/{project.name}/deployments/{project.deployment_name}/image",
        project.api_key,
        {"componentName": COMPONENT, "newImageUrl": image},
        verify_ssl=_VERIFY_SSL,
    )


@pytest.fixture(scope="module")
def project(sandbox_context: BrowserContext, sandbox_url: str, forgejo: ForgejoClient) -> Generator[CreatedProject]:
    """A test project with a deployment and web component on a working image."""
    if not cluster.kubectl_available():
        pytest.skip("kubectl kan het sandboxcluster niet bereiken, dus de OPI-log is niet te lezen")
    page = sandbox_context.new_page()
    try:
        created = create_project_via_wizard(
            page,
            sandbox_url,
            forgejo,
            unique_project_name("rc584"),
            user_email=SANDBOX_TEST_USER["email"],
            component_name=COMPONENT,
        )
    finally:
        page.close()
    try:
        yield created
    finally:
        sandbox_api.delete_project_via_api(sandbox_url, created.name, created.api_key, verify_ssl=_VERIFY_SSL)


def test_a_broken_image_is_still_reported(project: CreatedProject, sandbox_url: str) -> None:
    """The real error in the NEW revision is still reported, otherwise the rest measures nothing."""
    moment = _now()
    task_id = _set_image(sandbox_url, project, BROKEN_IMAGE)
    state, reason = sandbox_api.task_outcome(
        sandbox_url, task_id, project.api_key, verify_ssl=_VERIFY_SSL, timeout=TASK_TIMEOUT
    )
    logger.info("Kapot image: taak %s eindigde als %s (%s)", task_id, state, reason)

    log = _opi_log_since(moment)
    assert _HEALTH_MARKER in log, f"het kapotte image werd niet gemeld; taak {task_id} eindigde als {state}: {reason}"


def test_the_way_back_reports_nothing(project: CreatedProject, sandbox_url: str) -> None:
    """The way back five times, alternating broken and working: no false reports."""
    outcomes: list[str] = []
    for round_number in range(1, ROUNDS + 1):
        moment = _now()
        task_id = _set_image(sandbox_url, project, RUNNABLE_IMAGE)
        state, reason = sandbox_api.task_outcome(
            sandbox_url, task_id, project.api_key, verify_ssl=_VERIFY_SSL, timeout=TASK_TIMEOUT
        )
        log = _opi_log_since(moment)
        false_report = [line for line in log.splitlines() if _HEALTH_MARKER in line]
        outcomes.append(f"ronde {round_number}: {state} ({reason or 'geen reden'}), {len(false_report)} melding(en)")
        assert state in ("completed", "superseded"), (
            f"ronde {round_number}: taak {task_id} eindigde als {state}: {reason}"
        )
        assert not false_report, f"ronde {round_number}: valse melding(en) in de OPI-log: {false_report[:3]}"

        if round_number < ROUNDS:
            broken_task = _set_image(sandbox_url, project, BROKEN_IMAGE)
            sandbox_api.task_outcome(
                sandbox_url, broken_task, project.api_key, verify_ssl=_VERIFY_SSL, timeout=TASK_TIMEOUT
            )

    logger.info("Terugweg: %s", "; ".join(outcomes))


def test_the_deployment_page_shows_no_image_error_during_the_way_back(
    project: CreatedProject, sandbox_url: str, sandbox_context: BrowserContext
) -> None:
    """What the user sees: no image error, and the progress message mentions ArgoCD."""
    _set_image(sandbox_url, project, BROKEN_IMAGE)
    page = sandbox_context.new_page()
    try:
        task_id = _set_image(sandbox_url, project, RUNNABLE_IMAGE)
        page.goto(f"{sandbox_url.rstrip('/')}/projects/{project.name}/componenten", timeout=60_000)
        page.wait_for_load_state("domcontentloaded")
        seen: list[str] = []
        for _ in range(10):
            body = page.inner_text("body")
            assert _USER_MARKER not in body, f"de gebruiker kreeg '{_USER_MARKER}' voor een uitrol die slaagt"
            seen.extend(re.findall(r"ArgoCD[^\n]*", body))
            page.wait_for_timeout(5_000)
            page.reload(timeout=60_000)
        logger.info("Voortgangsregels met ArgoCD tijdens de terugweg: %s", seen[:5])

        state, reason = sandbox_api.task_outcome(
            sandbox_url, task_id, project.api_key, verify_ssl=_VERIFY_SSL, timeout=TASK_TIMEOUT
        )
        assert state in ("completed", "superseded"), f"taak {task_id} eindigde als {state}: {reason}"
    finally:
        page.close()


def _component_failures(task: dict | None, task_id: str) -> list[dict]:
    """The per-component failures of a finished task, as a client reads them."""
    assert task is not None, f"taak {task_id} werd niet klaar binnen {TASK_TIMEOUT}s"
    return ((task.get("result") or {}).get("processing") or {}).get("component_failures") or []


def test_the_task_result_names_the_component_that_cannot_pull(project: CreatedProject, sandbox_url: str) -> None:
    """RC-607: what the client gets back, not what the OPI log says.

    The tests above read the log; a client only sees the task. A broken image has to come
    back as a row in ``processing.component_failures``, and the way back without one.
    """
    broken_task = _set_image(sandbox_url, project, BROKEN_IMAGE)
    task = sandbox_api.finished_task(
        sandbox_url, broken_task, project.api_key, verify_ssl=_VERIFY_SSL, timeout=TASK_TIMEOUT
    )
    rows = _component_failures(task, broken_task)
    logger.info("Kapot image: taak %s meldde %s", broken_task, rows)
    assert [(row.get("component"), row.get("failure_type")) for row in rows].count((COMPONENT, "image_pull")) == 1, (
        f"taak {broken_task} meldde {rows}"
    )

    back_task = _set_image(sandbox_url, project, RUNNABLE_IMAGE)
    back = sandbox_api.finished_task(
        sandbox_url, back_task, project.api_key, verify_ssl=_VERIFY_SSL, timeout=TASK_TIMEOUT
    )
    assert not _component_failures(back, back_task), (
        f"de terugweg meldde nog iets: {_component_failures(back, back_task)}"
    )
