"""Sandbox acceptance for RC-564 and RC-582: block as the default, forgiving rule-id input,
the requests-per-second select, and the rules that carry the blockade staying on.

One project whose component carries the firewall WITHOUT a mode, so what is measured here
is the default. The steps follow the plan: the default refuses an attack, the form names
that default and offers the rate as a list, typed rule ids land as whole numbers whatever
separates them, a rate the API set outside the list stays selected, and a rate chosen in
the form reaches the sidecar's ConfigMap. RC-582 adds the other half: the form and the
API refuse a rule id that carries the blocking decision, while a detection rule still reaches
the sidecar and block keeps blocking an attack. A file committed straight into Forgejo is the measured
exception, see the xfail on the last test.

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
from tests.e2e.helpers import cluster, sandbox_api, service_config
from tests.e2e.helpers.edit_modal import EditModalHelper
from tests.e2e.helpers.lifecycle import CreatedProject, create_project_with_services

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from playwright.sync_api import BrowserContext, Page
    from tests.e2e.helpers.forgejo import ForgejoClient

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.own_project(reason="needs the firewall service in front of the component"),
]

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
    created: CreatedProject | None = None
    try:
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


# ---------------------------------------------------------------------------
# RC-582: the rules that carry the blockade cannot be switched off
# ---------------------------------------------------------------------------

#: The rule that answers an exceeded inbound anomaly score with a 403. Switching it off
#: would leave the component on block while it blocks nothing.
_BLOCKADE_RULE = 949110
#: A detection rule on the query string of an XSS attempt, so a legitimate way out of a
#: false positive. Not the 942 rule the attack below falls on.
_DETECTION_RULE = 941100


def _waf_configmap_data(project: str) -> str:
    """The conf files in the sidecar's ConfigMap, as one text."""
    namespace = _namespace(project)
    for item in cluster.get_json("configmap", namespace).get("items", []):
        if item["metadata"]["name"].endswith("-waf-conf"):
            return "\n".join(str(value) for value in (item.get("data") or {}).values())
    raise AssertionError(f"No -waf-conf ConfigMap in {namespace}")


def _disabled_rules_mutation(rules: list[int] | None) -> Callable[[dict[str, Any]], None]:
    """Set ``disabled-rules`` on every component carrying the firewall, or drop the key for None.

    A component that never had a config carries the service as a plain string.
    """

    def mutate(data: dict[str, Any]) -> None:
        for component in data.get("components") or []:
            services = component.get("services") or []
            for index, entry in enumerate(services):
                if entry == _WAF:
                    services[index] = {"reference": _WAF, "config": {}}
                elif not (isinstance(entry, dict) and entry.get("reference") == _WAF):
                    continue
                config = services[index].setdefault("config", {})
                if rules is None:
                    config.pop("disabled-rules", None)
                else:
                    config["disabled-rules"] = rules

    return mutate


def test_the_form_refuses_a_rule_that_carries_the_blockade(
    waf_project: CreatedProject, sandbox_url: str, sandbox_page: Page, forgejo: ForgejoClient, capture
) -> None:
    """Step 1: 949110 in the form gets an error, and the project file does not move."""
    before = _waf_config(forgejo, waf_project.name).get("disabled-rules")
    modal = _open_waf_form(sandbox_page, sandbox_url, waf_project.name)
    modal.fill_field(f"components[0]/{_FIELDS}disabled-rules", str(_BLOCKADE_RULE))
    service_config.modal_submit(sandbox_page)
    sandbox_page.wait_for_timeout(2000)
    capture(sandbox_page, "waf-blockade-rule-refused")

    body = sandbox_page.locator("#edit-section-inner").inner_text()
    assert "blokkeringsregels" in body.lower(), f"no readable error about the blocking rules:\n{body[:800]}"
    assert _waf_config(forgejo, waf_project.name).get("disabled-rules") == before, "a refused form still saved"


def test_the_api_refuses_a_rule_that_carries_the_blockade(
    waf_project: CreatedProject, sandbox_url: str, forgejo: ForgejoClient
) -> None:
    """Step 2: the same refusal on the config API, with the rule id in the answer."""
    before = _waf_config(forgejo, waf_project.name).get("disabled-rules")
    refused = _put_waf_config(sandbox_url, waf_project.name, waf_project.api_key, {"disabled-rules": [_BLOCKADE_RULE]})
    logger.info("API refusal -> %s: %s", refused.status_code, refused.text[:400])

    assert 400 <= refused.status_code < 500, f"{refused.status_code}: {refused.text}"
    assert str(_BLOCKADE_RULE) in refused.text, refused.text[:800]
    assert _waf_config(forgejo, waf_project.name).get("disabled-rules") == before, "a refused write still landed"


def test_a_detection_rule_still_reaches_the_sidecar(
    waf_project: CreatedProject, sandbox_url: str, sandbox_page: Page, forgejo: ForgejoClient, capture
) -> None:
    """Step 3: 941100 is accepted and is the only rule the ConfigMap removes."""
    modal = _open_waf_form(sandbox_page, sandbox_url, waf_project.name)
    modal.fill_field(f"components[0]/{_FIELDS}disabled-rules", str(_DETECTION_RULE))
    capture(sandbox_page, "waf-detection-rule-filled")
    service_config.modal_submit(sandbox_page)

    assert _wait_for_waf_config(forgejo, waf_project.name, "disabled-rules", [_DETECTION_RULE]) == [_DETECTION_RULE]

    def _rendered() -> bool:
        data = _waf_configmap_data(waf_project.name)
        return f"SecRuleRemoveById {_DETECTION_RULE}" in data

    assert cluster.wait_for(_rendered, timeout=600.0), "the ConfigMap never got the removal"
    rendered = _waf_configmap_data(waf_project.name).splitlines()
    removals = [line.strip() for line in rendered if "SecRuleRemoveById" in line]
    assert removals == [f"SecRuleRemoveById {_DETECTION_RULE}"], removals


def test_block_keeps_blocking_an_attack_with_a_detection_rule_off(waf_project: CreatedProject) -> None:
    """Step 4: the SQLi falls on a 942 rule, so it still gets a 403 next to the rule that is off."""
    assert cluster.wait_for_project_apps_healthy(waf_project.name, timeout=600.0), (
        f"The apps of {waf_project.name} did not become healthy"
    )
    url = _public_url(waf_project.name)
    with httpx.Client(verify=FORGEJO_VERIFY_SSL, timeout=30.0, follow_redirects=False) as client:
        attack = client.get(f"{url}{_ATTACK}")
    assert attack.status_code == 403, f"block let an SQLi through with {_DETECTION_RULE} off: {attack.status_code}"


@pytest.mark.xfail(
    reason=(
        "Measured on the sandbox (RC-582): a refresh of a file that came in over git reports "
        "'completed' and renders SecRuleRemoveById 949110. The chokepoint runs on the save paths "
        "(ProjectStore, ProjectManager), not on the processing of a file a tenant committed itself. "
        "Closing that hole is its own decision, see the PR of RC-582."
    ),
    strict=True,
)
def test_a_committed_file_that_switches_the_blockade_off_is_refused(
    waf_project: CreatedProject, sandbox_url: str, forgejo: ForgejoClient
) -> None:
    """Step 5: a file that came in over git is refused at the processing, not rendered."""
    forgejo.commit_project_yaml(
        waf_project.name, _disabled_rules_mutation([_BLOCKADE_RULE]), f"test: rc582 switches {_BLOCKADE_RULE} off"
    )
    try:
        stored = _waf_config(forgejo, waf_project.name).get("disabled-rules")
        assert stored == [_BLOCKADE_RULE], f"the commit never landed: {stored}"

        task_id = sandbox_api.start_task(
            sandbox_url,
            "POST",
            f"/api/v2/projects/{waf_project.name}/:refresh",
            waf_project.api_key,
            {},
            verify_ssl=FORGEJO_VERIFY_SSL,
        )
        status, reason = sandbox_api.task_outcome(
            sandbox_url, task_id, waf_project.api_key, verify_ssl=FORGEJO_VERIFY_SSL, timeout=600.0
        )
        logger.info("Refresh of a file with %s -> %s: %s", _BLOCKADE_RULE, status, reason)

        assert status == "failed", f"the processing accepted a file that switches {_BLOCKADE_RULE} off"
        assert str(_BLOCKADE_RULE) in (reason or ""), reason
        assert f"SecRuleRemoveById {_BLOCKADE_RULE}" not in _waf_configmap_data(waf_project.name)
    finally:
        # The save paths refuse this number, so OPI can no longer delete a project whose file
        # carries it: leaving it behind would cost a hand-edit in Forgejo on every run.
        forgejo.commit_project_yaml(waf_project.name, _disabled_rules_mutation(None), "test: rc582 takes it back off")
