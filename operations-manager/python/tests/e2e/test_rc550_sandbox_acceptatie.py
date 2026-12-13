"""RC-550 on the sandbox: the placement of a project database, through the wizard.

Three walks, one per acceptance step of the plan. The first two set the placement, the
version and the storage with real clicks, so they also measure the redraw after the
placement choice: without it the storage field is not on the screen yet.
"""

from __future__ import annotations

import contextlib
import logging
import os
from typing import TYPE_CHECKING

import pytest
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers.edit_modal import EditModalHelper
from tests.e2e.helpers.lifecycle import (
    RUNNABLE_IMAGE,
    create_project_with_services,
    naam_en_sleutel_na_de_wizard,
)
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

_SHARED_SERVER = "rig-db-rw.rig-system"


def _select_service(page: Page, name: str) -> None:
    checkbox = page.locator(f"input[name='services[]'][value='{name}']").first
    assert checkbox.count() > 0, f"service card '{name}' not on the services step"
    if not checkbox.is_checked():
        page.locator(f"[data-service='{name}']").first.click()


def _walk_the_wizard_with_a_database(
    page: Page,
    sandbox_url: str,
    *,
    display_name: str,
    description: str,
    scope: str,
    version: str,
    storage: str | None,
) -> None:
    """Create a project with the database service, choosing the placement and the version."""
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
            values = scope_select.first.locator("option").evaluate_all("o => o.map(x => x.value)")
            assert values == ["shared", "project"], f"scope options: {values}"
            scope_select.first.select_option(scope)
            if storage is None:
                assert page.locator("select[name*='postgresql-database/config/storage']").count() == 0, (
                    "a shared database offers a storage field"
                )
            else:
                # data-rerender: the step redraws itself, and only then is the storage field there.
                page.wait_for_selector("select[name*='postgresql-database/config/storage']", timeout=20000)
            version_select = page.locator("select[name*='postgresql-database/config/version']").first
            versions = version_select.locator("option").evaluate_all("o => o.map(x => x.value)")
            assert version in versions, f"versions: {versions}"
            version_select.select_option(version)
            if storage is not None:
                page.locator("select[name*='postgresql-database/config/storage']").first.select_option(storage)
        wizard.click_next()

    assert saw_database_step, "the database step never appeared in the create wizard"
    wizard.submit_wizard()


def test_a_project_scoped_cluster_on_18(sandbox_page: Page, sandbox_url: str, forgejo: ForgejoClient) -> None:
    """Step 1 of the acceptance: a cluster of the project's own, on 18, with 2Gi."""
    page = sandbox_page
    _walk_the_wizard_with_a_database(
        page,
        sandbox_url,
        display_name="rc550db",
        description="RC-550 project-scoped cluster on 18",
        scope="project",
        version="18",
        storage="2Gi",
    )
    project, api_key = naam_en_sleutel_na_de_wizard(page, sandbox_url, forgejo, timeout=900)
    try:
        config = _database_config(forgejo, project)
        assert config.get("scope") == "project", f"the wizard wrote no project-scoped cluster: {config}"
        assert config.get("version") == "18", f"the wizard did not write the version: {config}"
        assert config.get("storage") == "2Gi", f"the wizard did not write the storage: {config}"
    finally:
        # Through the portal, like every other sandbox round: a project left behind jams the
        # next task on this cluster.
        with contextlib.suppress(Exception):
            sandbox_api.delete_project_via_api(sandbox_url, project, api_key, verify_ssl=_API_VERIFY_SSL)


def test_a_shared_database_on_17(sandbox_page: Page, sandbox_url: str, forgejo: ForgejoClient) -> None:
    """Step 3 of the acceptance: a shared database on 17 lands on the platform server.

    The project gets no cluster of its own, and both choices are read-only afterwards.
    """
    page = sandbox_page
    _walk_the_wizard_with_a_database(
        page,
        sandbox_url,
        display_name="rc550sh",
        description="RC-550 shared database on 17",
        scope="shared",
        version="17",
        storage=None,
    )
    project, api_key = naam_en_sleutel_na_de_wizard(page, sandbox_url, forgejo, timeout=900)
    try:
        config = _database_config(forgejo, project)
        assert config.get("scope", "shared") == "shared", f"the wizard wrote no shared database: {config}"
        assert config.get("version") == "17", f"the wizard did not write the version: {config}"
        assert "storage" not in config, f"a shared database carries no storage of its own: {config}"

        if cluster.kubectl_available():
            infra_namespace = f"rig-{project}-infrastructure"
            own_clusters = (
                cluster.cnpg_cluster_names(infra_namespace) if cluster.namespace_exists(infra_namespace) else []
            )
            assert own_clusters == [], f"a shared database provisioned a cluster of its own: {own_clusters}"
            deployment = forgejo.get_first_deployment_name(project)
            secret = cluster.deployment_database_secret(project, deployment)
            host = secret.get("DATABASE_SERVER_HOST", "")
            assert host.startswith(_SHARED_SERVER), f"the app was not pointed at the shared server: {host}"
        else:
            logger.warning("kubectl cannot reach a cluster: the placement is only measured in the project file")

        _assert_the_choices_are_read_only(page, sandbox_url, project, scope="shared", version="17")
    finally:
        with contextlib.suppress(Exception):
            sandbox_api.delete_project_via_api(sandbox_url, project, api_key, verify_ssl=_API_VERIFY_SSL)


def test_a_namespace_postgres_project_with_one_instance_keeps_saving(
    sandbox_page: Page, sandbox_url: str, forgejo: ForgejoClient
) -> None:
    """Step 5 of the acceptance: the instances bound refuses nothing that stands at 1.

    ``namespace-postgresql-database`` is hidden in the wizard, so the project is created
    without a database and the service is added over the v2 API, like
    ``test_sandbox_all_services`` does. Then an edit elsewhere in the project (its
    description) has to save without a word about instances: every save revalidates the
    whole file, the new bound included.
    """
    page = sandbox_page
    created = create_project_with_services(
        page,
        sandbox_url,
        forgejo,
        "rc550ns",
        user_email=_USER_EMAIL,
        services=["publish-on-web"],
        create_timeout=900.0,
    )
    project, api_key = created.name, created.api_key
    try:
        _run_to_completion(
            sandbox_url,
            api_key,
            "POST",
            f"/api/v2/projects/{project}/services",
            {"service": "namespace-postgresql-database", "components": ["web"]},
            what="adding namespace-postgresql-database",
        )
        _run_to_completion(
            sandbox_url,
            api_key,
            "PUT",
            f"/api/v2/projects/{project}/services/namespace-postgresql-database/config/project",
            {"instances": 1, "storage": "1Gi"},
            what="instances: 1",
        )
        stored = _service_config(forgejo, project, "namespace-postgresql-database")
        assert stored.get("instances") == 1, f"instances: 1 is not in the project file: {stored}"

        modal = EditModalHelper(page, sandbox_url, project, action_timeout_ms=30000)
        modal.open_detail_page()
        modal.open_edit_modal("modal-edit-identity", "Projectgegevens bewerken")
        modal.fill_field("description", "RC-550 step 5: an edit elsewhere")
        modal.submit_step()
        modal.wait_for_success()
        body = modal.get_body_text()
        assert "Wijzigingen opgeslagen" in body, f"the edit was not saved: {body[:400]}"
        assert "instance" not in body.lower(), f"the save complained about instances: {body[:400]}"
        assert _service_config(forgejo, project, "namespace-postgresql-database").get("instances") == 1, (
            "the save dropped instances from the project file"
        )
    finally:
        with contextlib.suppress(Exception):
            sandbox_api.delete_project_via_api(sandbox_url, project, api_key, verify_ssl=_API_VERIFY_SSL)


def _run_to_completion(sandbox_url: str, api_key: str, method: str, path: str, body: dict, *, what: str) -> None:
    """Fire an async v2 call and require that its task finished."""
    task_id = sandbox_api.start_task(sandbox_url, method, path, api_key, body, verify_ssl=_API_VERIFY_SSL)
    state, reason = sandbox_api.task_outcome(sandbox_url, task_id, api_key, verify_ssl=_API_VERIFY_SSL, timeout=600)
    assert state in ("completed", "superseded"), f"{what} failed: {reason}"


def _assert_the_choices_are_read_only(page: Page, sandbox_url: str, project: str, *, scope: str, version: str) -> None:
    """The placement and the version of a standing database can only be read back."""
    page.goto(f"{sandbox_url.rstrip('/')}/projects/{project}/modal-wizard/modal-edit-postgresql-schemas")
    page.wait_for_load_state("networkidle")
    for field, standing in (("scope", scope), ("version", version)):
        select = page.locator(f"select[name*='postgresql-database/config/{field}']").first
        assert select.count() > 0, f"no '{field}' field on the edit modal of '{project}'"
        values = select.locator("option").evaluate_all("o => o.map(x => x.value)")
        assert values == [standing], f"'{field}' offers more than the standing value: {values}"
        assert select.is_disabled(), f"'{field}' is not read-only on a standing database"


def _database_config(forgejo: ForgejoClient, project_name: str) -> dict:
    return _service_config(forgejo, project_name, "postgresql-database")


def _service_config(forgejo: ForgejoClient, project_name: str, service: str) -> dict:
    data = forgejo.get_project_yaml(project_name) or {}
    for entry in data.get("services") or []:
        if isinstance(entry, dict) and entry.get("name") == service:
            return entry.get("config") or {}
        if isinstance(entry, dict) and service in entry:
            return (entry[service] or {}).get("config") or {}
    return {}
