"""An edit in the portal no longer rolls back a change that landed while it was open (RC-614).

The modal seeds its session when it opens and writes the paths its flow declares. A path with
a wildcard is written whole, so a pipeline that set an image through the API between open and
save used to be rolled back to the stand of the open, and the store never saw a conflict
because its compare-and-swap base was that same fresh read (card #401).

Measured here on a real cluster, through the real modal and the real API:

1. no collision, but a change in between: both survive;
2. a collision on the same image: a message, no 500, and the API's image stands;
3. nothing in between: saving works as it always did.

The full-page edit wizard (``POST /forms/wizard/edit-project/edit/<project>``) shares the
save path, but has no button in the portal any more, so it is measured in the unit tests
(``tests/test_wizard_edit_write_paths.py``) instead of here.

Needs a running sandbox and ``E2E_BASE_URL``:

    task test-e2e-sandbox
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

import pytest
from tests.e2e.conftest import FORGEJO_VERIFY_SSL, SANDBOX_TEST_USER
from tests.e2e.helpers import sandbox_api
from tests.e2e.helpers.edit_modal import EditModalHelper
from tests.e2e.helpers.lifecycle import RUNNABLE_IMAGE, CreatedProject, create_project_via_wizard
from tests.e2e.helpers.wizard import unique_project_name

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from playwright.sync_api import BrowserContext, Page
    from tests.e2e.helpers.forgejo import ForgejoClient

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.own_project(reason="writes to the project it measures, from two sides at once"),
]

_VERIFY_SSL = FORGEJO_VERIFY_SSL

#: The sandbox answers slower than the local harness; a step swap may take this long.
_ACTION_TIMEOUT_MS = 60000

#: The same image by digest: a second reference the validator and the schema accept, and one
#: that still pulls, so the rollout a swap triggers comes up.
_IMAGE_BY_DIGEST = (
    "ghcr.io/minbzk/base-images/e2e-allservices@sha256:df00abd79236c6c14b30b9f860baf2dc0b9f46e5ed02b395b05c43b314ea42e3"
)


#: What the modal puts in the field in the collision scenario: a third valid reference, never
#: written because that save is refused, so it does not have to pull.
_UI_ONLY_IMAGE = "ghcr.io/minbzk/base-images/e2e-allservices:rc614-ui"


@pytest.fixture(scope="module")
def edit_project(
    sandbox_context: BrowserContext,
    sandbox_url: str,
    forgejo: ForgejoClient,
) -> Generator[CreatedProject]:
    """One project with a single component and deployment, shared by this module."""
    page = sandbox_context.new_page()
    created: CreatedProject | None = None
    try:
        created = create_project_via_wizard(
            page,
            sandbox_url,
            forgejo,
            unique_project_name("gelijk"),
            user_email=SANDBOX_TEST_USER["email"],
        )
        yield created
    finally:
        page.close()
        if created is not None:
            sandbox_api.delete_project_via_api(sandbox_url, created.name, created.api_key, verify_ssl=_VERIFY_SSL)


def _other_reference(current: str) -> str:
    """The other of the two references to the runnable image, so a swap always changes it."""
    return RUNNABLE_IMAGE if current == _IMAGE_BY_DIGEST else _IMAGE_BY_DIGEST


def _image_in_file(forgejo: ForgejoClient, project: CreatedProject) -> str:
    """The image of the first component of the first deployment, as git holds it."""
    data = forgejo.get_project_yaml(project.name) or {}
    return (data.get("deployments") or [{}])[0].get("components", [{}])[0].get("image", "")


def _set_image_via_api(sandbox_url: str, project: CreatedProject, image: str) -> str:
    """What a pipeline does between open and save: replace the image of one component."""
    return sandbox_api.start_task(
        sandbox_url,
        "PUT",
        f"/api/v2/projects/{project.name}/deployments/{project.deployment_name}/image",
        project.api_key,
        {"componentName": "web", "newImageUrl": image},
        verify_ssl=_VERIFY_SSL,
    )


def _wait_until(check: Callable[[], bool], *, timeout_s: float = 180.0, what: str = "") -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(3)
    raise AssertionError(f"timed out waiting for {what}")


def _open_identity_modal(page: Page, sandbox_url: str, project: CreatedProject) -> EditModalHelper:
    modal = EditModalHelper(page, sandbox_url, project.name, action_timeout_ms=_ACTION_TIMEOUT_MS)
    modal.open_detail_page()
    modal.open_edit_modal("modal-edit-identity", "Projectgegevens bewerken")
    return modal


def test_an_image_set_while_the_modal_was_open_survives_the_save(
    sandbox_page: Page, sandbox_url: str, edit_project: CreatedProject, forgejo: ForgejoClient
) -> None:
    """Scenario 1: the modal changes the name, the API changes an image. Both stand."""
    modal = _open_identity_modal(sandbox_page, sandbox_url, edit_project)

    before = _image_in_file(forgejo, edit_project)
    assert before, "the project file has no image to change"
    other = _other_reference(before)
    _set_image_via_api(sandbox_url, edit_project, other)
    _wait_until(
        lambda: _image_in_file(forgejo, edit_project) == other,
        what="the API image to reach the project file",
    )

    new_name = "Naam na een wijziging van tussendoor"
    modal.fill_field("display-name", new_name)
    modal.submit_step()
    modal.wait_for_success()

    _wait_until(
        lambda: (forgejo.get_project_yaml(edit_project.name) or {}).get("display-name") == new_name,
        what="the new display name to reach the project file",
    )
    assert _image_in_file(forgejo, edit_project) == other, (
        "the save rolled the API's image back to the stand of the open"
    )


def test_a_collision_on_the_same_image_is_refused_with_a_message(
    sandbox_page: Page, sandbox_url: str, edit_project: CreatedProject, forgejo: ForgejoClient
) -> None:
    """Scenario 2: both sides move the same image. The modal says so, and the API's wins."""
    data = forgejo.get_project_yaml(edit_project.name) or {}
    index = 0
    field = f"deployments[{index}]/components[0]/image"

    modal = EditModalHelper(sandbox_page, sandbox_url, edit_project.name, action_timeout_ms=_ACTION_TIMEOUT_MS)
    modal.open_detail_page()
    modal.open_edit_modal(f"modal-edit-deployment-{index}", "Deployment bewerken")
    assert sandbox_page.locator(f"[name='{field}']").count() > 0, (
        f"the deployment modal does not offer the image field ({field})"
    )

    before = _image_in_file(forgejo, edit_project)
    api_image = _other_reference(before)
    _set_image_via_api(sandbox_url, edit_project, api_image)
    _wait_until(
        lambda: _image_in_file(forgejo, edit_project) == api_image,
        what="the API image to reach the project file",
    )

    modal.fill_field(field, _UI_ONLY_IMAGE)
    modal.submit_step()

    body = modal.get_body_text()
    assert "gewijzigd terwijl jij aan het bewerken was" in body, f"no conflict message in the modal: {body[:400]}"
    assert _image_in_file(forgejo, edit_project) == api_image, "the refused save wrote anyway"
    assert (forgejo.get_project_yaml(edit_project.name) or {}).get("name") == data.get("name")


def test_an_edit_with_nothing_in_between_still_saves(
    sandbox_page: Page, sandbox_url: str, edit_project: CreatedProject, forgejo: ForgejoClient
) -> None:
    """Scenario 4: the ordinary case keeps working, unchanged."""
    modal = _open_identity_modal(sandbox_page, sandbox_url, edit_project)

    description = f"Zonder iets van tussendoor {int(time.time())}"
    modal.fill_field("description", description)
    modal.submit_step()
    modal.wait_for_success()

    _wait_until(
        lambda: (forgejo.get_project_yaml(edit_project.name) or {}).get("description") == description,
        what="the new description to reach the project file",
    )
