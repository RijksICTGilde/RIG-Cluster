"""Sandbox acceptance for RC-564: block as the default, forgiving rule-id input, and the
requests-per-second select.

One project whose component carries the firewall WITHOUT a mode, so what is measured here
is the default. The steps follow the plan: the default refuses an attack, the form names
that default and offers the rate as a list, typed rule ids land as whole numbers whatever
separates them, a rate the API set outside the list stays selected, and a rate chosen in
the form reaches the sidecar's ConfigMap.

Requires a running sandbox and E2E_BASE_URL. Run with:

    E2E_BASE_URL=https://zad.sandbox.rijksapp.dev \
    uv run pytest tests/e2e/test_sandbox_waf_default_block.py -m "e2e and sandbox" --timeout=1800
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from tests.e2e.conftest import FORGEJO_VERIFY_SSL, SANDBOX_TEST_USER
from tests.e2e.helpers import cluster, service_config
from tests.e2e.helpers.edit_modal import EditModalHelper
from tests.e2e.helpers.lifecycle import CreatedProject, create_project_with_services

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Generator

    from playwright.sync_api import BrowserContext, Page
    from tests.e2e.helpers.forgejo import ForgejoClient

pytestmark = [pytest.mark.e2e, pytest.mark.sandbox]

_USER_EMAIL = SANDBOX_TEST_USER["email"]
_COMPONENT = "web"
_WAF = "web-application-firewall"
#: An SQL injection in the query string: CRS refuses this, so block answers 403.
_ATTACK = "?id=1%27%20OR%201%3D1--%20zadrc564"
#: How a component's firewall fields are named in the form. The form holds a service's
#: component config under ``_services-config``, not under the component's ``services`` list.
_FIELDS = f"_services-config{{{_WAF}}}/config/"


@pytest.fixture(scope="module")
def waf_project(sandbox_context: BrowserContext, sandbox_url: str, forgejo: ForgejoClient) -> Generator[CreatedProject]:
    """A project with the firewall on its only component and no mode in the file."""
    page = sandbox_context.new_page()
    created = create_project_with_services(
        page,
        sandbox_url,
        forgejo,
        "rc564waf",
        user_email=_USER_EMAIL,
        services=["publish-on-web", _WAF],
        component_name=_COMPONENT,
        create_timeout=900.0,
    )
    try:
        yield created
    finally:
        page.close()
        cluster.force_cleanup_project(created.name)


def _namespace(project: str) -> str:
    return f"rig-{project}"


def _public_url(project: str) -> str:
    """The host the router publishes for this component, read off its Ingress or HTTPRoute."""
    namespace = _namespace(project)
    for ingress in cluster.get_json("ingress", namespace).get("items", []):
        for rule in ingress["spec"].get("rules", []):
            if rule.get("host"):
                return f"https://{rule['host']}/"
    for route in cluster.get_json("httproutes.gateway.networking.k8s.io", namespace).get("items", []):
        for host in route["spec"].get("hostnames", []):
            return f"https://{host}/"
    raise AssertionError(f"No published host for {project} in {namespace}")


def _waf_config(forgejo: ForgejoClient, project: str) -> dict[str, Any]:
    """The firewall's config block on the component, as the project file holds it."""
    data = forgejo.get_project_yaml(project) or {}
    for component in data.get("components") or []:
        if component.get("name") != _COMPONENT:
            continue
        for entry in component.get("services") or []:
            if isinstance(entry, dict) and entry.get("reference") == _WAF:
                return entry.get("config") or {}
    return {}


def _wait_for_waf_config(
    forgejo: ForgejoClient, project: str, key: str, wanted: Any, timeout_s: float = 180.0
) -> Any:  # a project-file value
    """Poll the project file until *key* holds *wanted* (a save commits and reprocesses)."""
    deadline = time.monotonic() + timeout_s
    value = _waf_config(forgejo, project).get(key)
    while value != wanted and time.monotonic() < deadline:
        time.sleep(4)
        value = _waf_config(forgejo, project).get(key)
    return value


def _put_waf_config(base_url: str, project: str, api_key: str, config: dict[str, Any]) -> httpx.Response:
    path = f"/api/v2/projects/{project}/services/{_WAF}/config/component/{_COMPONENT}"
    with httpx.Client(verify=FORGEJO_VERIFY_SSL, timeout=180.0) as client:
        return client.put(f"{base_url.rstrip('/')}{path}", json=config, headers={"X-API-Key": api_key})


def _open_waf_form(page: Page, sandbox_url: str, project: str) -> EditModalHelper:
    """Open the components modal and step to the firewall's fields."""
    modal = EditModalHelper(page, sandbox_url, project)
    modal.open_detail_page()
    modal.open_edit_modal("modal-edit-components", "Components beheren")
    assert service_config.modal_advance_to_field(page, f"{_FIELDS}mode"), (
        "the components modal never reached the firewall's fields"
    )
    return modal


def _select(page: Page, field: str):  # a playwright locator
    return page.locator(f"#edit-section-inner select[name*='{_FIELDS}{field}']")


def _option_labels(page: Page, field: str) -> list[str]:
    return [(text or "").strip() for text in _select(page, field).first.locator("option").all_text_contents()]


def _selected_value(page: Page, field: str) -> str:
    return _select(page, field).first.input_value()


def test_the_default_refuses_an_attack_and_passes_a_normal_request(waf_project: CreatedProject) -> None:
    """Step 1: no mode in the file means block, so an SQLi gets a 403 and the rest a 200."""
    namespace = _namespace(waf_project.name)
    assert cluster.wait_for(lambda: _WAF in cluster.pod_container_names(namespace), timeout=900.0), (
        f"No firewall sidecar appeared in {namespace}"
    )
    assert cluster.wait_for_project_apps_healthy(waf_project.name, timeout=600.0), (
        f"The apps of {waf_project.name} did not become healthy"
    )
    url = _public_url(waf_project.name)

    with httpx.Client(verify=FORGEJO_VERIFY_SSL, timeout=30.0, follow_redirects=False) as client:
        attack = client.get(f"{url}{_ATTACK}")
        normal = client.get(url)
    logger.info("Attack -> %s, normal -> %s at %s", attack.status_code, normal.status_code, url)

    assert attack.status_code == 403, f"The default let an SQLi through: {attack.status_code}"
    assert normal.status_code == 200, f"A normal request was not served: {normal.status_code}"


def test_the_form_names_the_block_default_and_offers_the_rate_as_a_list(
    waf_project: CreatedProject, sandbox_url: str, sandbox_page: Page, capture
) -> None:
    """Step 2: the mode says what the empty choice does, and the rate is a select."""
    _open_waf_form(sandbox_page, sandbox_url, waf_project.name)
    capture(sandbox_page, "waf-component-form")

    mode_labels = _option_labels(sandbox_page, "mode")
    assert "Standaard (block: weigeren met een 403)" in mode_labels, mode_labels
    assert _selected_value(sandbox_page, "mode") == "", "a project without a mode must show the default"

    assert _select(sandbox_page, "rate-limit").count() > 0, "requests per second is not a select"
    options = _select(sandbox_page, "rate-limit").first.locator("option").all()
    values = [option.get_attribute("value") for option in options]
    assert values == ["", "0", "20", "50", "100"], values
    assert "20" in _option_labels(sandbox_page, "rate-limit")[0], _option_labels(sandbox_page, "rate-limit")


def test_typed_rule_ids_land_as_whole_numbers(
    waf_project: CreatedProject, sandbox_url: str, sandbox_page: Page, forgejo: ForgejoClient, capture
) -> None:
    """Step 3: whatever separates the numbers, the file holds a list of integers."""
    modal = _open_waf_form(sandbox_page, sandbox_url, waf_project.name)
    field = f"components[0]/{_FIELDS}disabled-rules"
    modal.fill_field(field, "920440 911100,  942100;")
    capture(sandbox_page, "waf-disabled-rules-filled")
    service_config.modal_submit(sandbox_page)

    stored = _wait_for_waf_config(forgejo, waf_project.name, "disabled-rules", [920440, 911100, 942100])
    assert stored == [920440, 911100, 942100], stored
    assert all(type(rule) is int for rule in stored), stored


def test_input_without_a_number_is_refused_and_nothing_is_saved(
    waf_project: CreatedProject, sandbox_url: str, sandbox_page: Page, forgejo: ForgejoClient, capture
) -> None:
    """Step 3, the other half: text that holds no number gets an error, not a save."""
    before = _waf_config(forgejo, waf_project.name).get("disabled-rules")
    modal = _open_waf_form(sandbox_page, sandbox_url, waf_project.name)
    modal.fill_field(f"components[0]/{_FIELDS}disabled-rules", "geen getal")
    service_config.modal_submit(sandbox_page)
    sandbox_page.wait_for_timeout(2000)
    capture(sandbox_page, "waf-disabled-rules-refused")

    body = sandbox_page.locator("#edit-section-inner").inner_text()
    assert "regelnummers" in body.lower(), f"no readable error about the rule ids:\n{body[:800]}"
    assert _waf_config(forgejo, waf_project.name).get("disabled-rules") == before, "a refused form still saved"


def test_a_rate_the_api_set_stays_selected_and_survives_another_save(
    waf_project: CreatedProject, sandbox_url: str, sandbox_page: Page, forgejo: ForgejoClient, capture
) -> None:
    """Step 4: 30 is not in the list, so the form has to offer it and keep it."""
    accepted = _put_waf_config(sandbox_url, waf_project.name, waf_project.api_key, {"rate-limit": 30})
    assert accepted.status_code == 202, f"{accepted.status_code}: {accepted.text}"
    assert _wait_for_waf_config(forgejo, waf_project.name, "rate-limit", 30) == 30, "the API write never landed"

    modal = _open_waf_form(sandbox_page, sandbox_url, waf_project.name)
    capture(sandbox_page, "waf-rate-limit-thirty")
    assert _selected_value(sandbox_page, "rate-limit") == "30", _option_labels(sandbox_page, "rate-limit")

    modal.fill_field(f"components[0]/{_FIELDS}disabled-rules", "920440")
    service_config.modal_submit(sandbox_page)
    assert _wait_for_waf_config(forgejo, waf_project.name, "disabled-rules", [920440]) == [920440]
    assert _waf_config(forgejo, waf_project.name).get("rate-limit") == 30, "saving another field changed the rate"

    refused = _put_waf_config(sandbox_url, waf_project.name, waf_project.api_key, {"rate-limit": 101})
    assert refused.status_code == 422, f"{refused.status_code}: {refused.text}"


def test_a_rate_chosen_in_the_form_reaches_the_sidecar(
    waf_project: CreatedProject, sandbox_url: str, sandbox_page: Page, forgejo: ForgejoClient, capture
) -> None:
    """Step 5: 50 from the select is in the project file and in the nginx ConfigMap."""
    _open_waf_form(sandbox_page, sandbox_url, waf_project.name)
    # Plain select_option: the rate does not steer any other field, so picking a value
    # fires no step request and there is no re-render to wait for.
    _select(sandbox_page, "rate-limit").first.select_option("50")
    capture(sandbox_page, "waf-rate-limit-fifty")
    service_config.modal_submit(sandbox_page)

    assert _wait_for_waf_config(forgejo, waf_project.name, "rate-limit", 50) == 50, "the chosen rate was not saved"

    namespace = _namespace(waf_project.name)

    def _rendered() -> bool:
        config_map = cluster.get_json("configmap", namespace)
        for item in config_map.get("items", []):
            if item["metadata"]["name"].endswith("-waf-conf") and "rate=50r/s" in str(item.get("data", {})):
                return True
        return False

    assert cluster.wait_for(_rendered, timeout=600.0), f"No ConfigMap in {namespace} carries rate=50r/s"
