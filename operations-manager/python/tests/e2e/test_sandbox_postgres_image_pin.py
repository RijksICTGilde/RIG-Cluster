"""RC-638 on the sandbox: a new database starts on the tag from the platform images.yaml.

The default image of a project's own cluster comes from ``postgres-17`` / ``postgres-18``
in ``opi/services/catalog/platform/images.yaml``. This walks the wizard for both versions
and reads the CNPG Cluster's ``spec.imageName`` back from the cluster, so the rendered
manifest is measured. The third walk sets an explicit image and checks that it stays.
"""

from __future__ import annotations

import contextlib
import logging
import os
from typing import TYPE_CHECKING

import pytest
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers.lifecycle import RUNNABLE_IMAGE, naam_en_sleutel_na_de_wizard
from tests.e2e.helpers.wizard import WizardHelper, veldbesturing

if TYPE_CHECKING:
    from playwright.sync_api import Page
    from tests.e2e.helpers.forgejo import ForgejoClient

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.own_project(reason="the acceptance walk owns the project from creation to deletion"),
]

_USER_EMAIL = os.environ.get("E2E_SANDBOX_USER", "admin@sandbox.rijksapp.dev")
_API_VERIFY_SSL = os.environ.get("E2E_API_VERIFY_SSL", "false").lower() in ("1", "true", "yes")

#: The platform tag a project's own cluster runs per major, as images.yaml declares it.
_EXPECTED = {
    "17": "ghcr.io/cloudnative-pg/postgresql:17",
    "18": "ghcr.io/cloudnative-pg/postgresql:18",
}

#: A real, pullable CNPG tag for 17, to prove an explicit image is left alone.
_EXPLICIT_IMAGE = "ghcr.io/cloudnative-pg/postgresql:17.11"


def _select_service(page: Page, name: str) -> None:
    checkbox = page.locator(f"input[name='services[]'][value='{name}']").first
    assert checkbox.count() > 0, f"service card '{name}' not on the services step"
    if not checkbox.is_checked():
        page.locator(f"[data-service='{name}']").first.click()


def _walk_the_wizard_with_a_project_database(
    page: Page, sandbox_url: str, *, display_name: str, description: str, version: str
) -> None:
    """Create a project-scoped database on ``version`` with no explicit image."""
    wizard = WizardHelper(page, sandbox_url)
    wizard.open_create_wizard()
    wizard.fill_identity(display_name=display_name, description=description)
    wizard.click_next()
    _select_service(page, "publish-on-web")
    _select_service(page, "postgresql-database")
    wizard.click_next()

    saw_database_step = False
    for _ in range(16):
        page.wait_for_load_state("networkidle")
        if page.locator("button:has-text('Project aanmaken'), button:has-text('Indienen')").count() > 0:
            break
        email = veldbesturing(page, "users[0]/email")
        if email.count() > 0 and (email.first.input_value() or "") == "":
            wizard.fill_team(email=_USER_EMAIL)
        if page.locator("[name='components[0]/name']").count() > 0:
            wizard.fill_component(name="web", image=RUNNABLE_IMAGE)
        scope_select = page.locator("select[name*='postgresql-database/config/scope']")
        if scope_select.count() > 0:
            saw_database_step = True
            scope_select.first.select_option("project")
            page.wait_for_selector("select[name*='postgresql-database/config/storage']", timeout=20000)
            version_select = page.locator("select[name*='postgresql-database/config/version']").first
            version_select.select_option(version)
        wizard.click_next()

    assert saw_database_step, "the database step never appeared in the create wizard"
    wizard.submit_wizard()


def _cluster_image_name(project: str) -> str:
    """The ``imageName`` of the project's own CNPG Cluster, or "" while it is not there yet."""
    namespace = f"rig-{project}-infrastructure"
    if not cluster.namespace_exists(namespace):
        return ""
    clusters = cluster.get_json_strict("get", "clusters.postgresql.cnpg.io", "-n", namespace).get("items") or []
    if not clusters:
        return ""
    return str((clusters[0].get("spec") or {}).get("imageName") or "")


def _wait_for_image(project: str, expected: str) -> str:
    cluster.wait_for(lambda: _cluster_image_name(project) == expected, timeout=300.0)
    return _cluster_image_name(project)


def _create(page: Page, sandbox_url: str, forgejo: ForgejoClient, display_name: str, version: str) -> tuple[str, str]:
    _walk_the_wizard_with_a_project_database(
        page, sandbox_url, display_name=display_name, description=f"RC-638 image pin {version}", version=version
    )
    return naam_en_sleutel_na_de_wizard(page, sandbox_url, forgejo, timeout=900)


@pytest.mark.parametrize("version", ["17", "18"])
def test_a_new_database_takes_its_tag_from_images_yaml(
    sandbox_page: Page, sandbox_url: str, forgejo: ForgejoClient, version: str
) -> None:
    """No explicit image: the rendered imageName is the images.yaml tag of the chosen major."""
    project, api_key = _create(sandbox_page, sandbox_url, forgejo, f"rc638v{version}", version)
    try:
        assert _wait_for_image(project, _EXPECTED[version]) == _EXPECTED[version]
    finally:
        with contextlib.suppress(Exception):
            sandbox_api.delete_project_via_api(sandbox_url, project, api_key, verify_ssl=_API_VERIFY_SSL)


def test_an_explicit_image_is_left_alone(sandbox_page: Page, sandbox_url: str, forgejo: ForgejoClient) -> None:
    """An image the project names itself wins and is not replaced by the version's tag."""
    project, api_key = _create(sandbox_page, sandbox_url, forgejo, "rc638ex", "17")
    try:
        task_id = sandbox_api.start_task(
            sandbox_url,
            "PUT",
            f"/api/v2/projects/{project}/services/postgresql-database/config/project",
            api_key,
            {"scope": "project", "image": _EXPLICIT_IMAGE},
            verify_ssl=_API_VERIFY_SSL,
        )
        state, reason = sandbox_api.task_outcome(sandbox_url, task_id, api_key, verify_ssl=_API_VERIFY_SSL, timeout=600)
        assert state in ("completed", "superseded"), f"setting an explicit image failed: {reason}"
        assert _wait_for_image(project, _EXPLICIT_IMAGE) == _EXPLICIT_IMAGE
    finally:
        with contextlib.suppress(Exception):
            sandbox_api.delete_project_via_api(sandbox_url, project, api_key, verify_ssl=_API_VERIFY_SSL)
