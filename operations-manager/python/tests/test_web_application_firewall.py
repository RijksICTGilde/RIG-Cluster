"""The web-application-firewall service: the sidecar chain, the rendering, the guards.

Four cases run through most of this: no fronting sidecar, the authorization wall only, the
firewall only, and both. Those four are what the chain exists for.
"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from opi.forms.editables.engine import validate_field
from opi.forms.editables.processor import EditableFormProcessor
from opi.forms.editables.reindex import materialize_wildcard_visualizer
from opi.forms.visualizers.bridge import editable_to_form_field
from opi.forms.visualizers.providers import WafRateLimitOptionsProvider
from opi.forms.widgets.lotc import LOTCWidgetAdapter
from opi.generation.manifests import render_template
from opi.manager.project.manifests.contributions import apply_manifest_contributions
from opi.services.catalog.base import ManifestContext, ManifestContribution
from opi.services.catalog.web_application_firewall import DEFAULT_RATE_LIMIT, WAF_PORT
from opi.services.catalog.web_application_firewall.config_model import RATE_LIMIT_CHOICES, WebApplicationFirewallConfig
from opi.services.catalog.web_application_firewall.editables import (
    WAF_DISABLED_RULES_EDITABLE,
    WAF_RATE_LIMIT_EDITABLE,
)
from opi.services.catalog.web_application_firewall.visualizers import WAF_RATE_LIMIT
from opi.services.project_validation import ProjectIntegrityError, validate_project_structure
from opi.services.registry import component_fronting_services, fronting_service_ports, get_service
from opi.services.services_enums import ServiceType
from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[3]
FEATURE_DOC = REPO_ROOT / "features/web-application-firewall.md"
SERVICE_HELP = Path(__file__).resolve().parents[1] / "opi/services/catalog/web_application_firewall/help.md"

WALL = ServiceType.AUTHORIZATION_WALL.value
WAF = ServiceType.WEB_APPLICATION_FIREWALL.value
APP_PORT = 8080
WALL_PORT = 4180

WALL_CONTRIBUTION = ManifestContribution(front_port=WALL_PORT, sidecars=["authorization-wall"])
WAF_CONTRIBUTION = ManifestContribution(front_port=WAF_PORT, sidecars=["web-application-firewall"])


def _chain(contributions: list[ManifestContribution]) -> dict[str, Any]:
    variables: dict[str, Any] = {"application_port": APP_PORT, "service_port": APP_PORT}
    apply_manifest_contributions(variables, contributions)
    return variables


# ---------------------------------------------------------------------------
# The chain of fronting sidecars
# ---------------------------------------------------------------------------


def test_no_fronting_sidecar_leaves_the_service_port_alone() -> None:
    variables = _chain([])
    assert variables["service_port"] == APP_PORT
    assert "sidecar_upstreams" not in variables


def test_one_fronting_sidecar_takes_the_application_port_as_upstream() -> None:
    variables = _chain([WALL_CONTRIBUTION])
    assert variables["service_port"] == WALL_PORT
    assert variables["sidecar_upstreams"] == {"authorization-wall": APP_PORT}


def test_two_fronting_sidecars_chain_in_manifest_order() -> None:
    """The firewall fronts the wall: it keeps the wall's port as its upstream."""
    variables = _chain([WALL_CONTRIBUTION, WAF_CONTRIBUTION])
    assert variables["service_port"] == WAF_PORT
    assert variables["sidecar_upstreams"] == {
        "authorization-wall": APP_PORT,
        "web-application-firewall": WALL_PORT,
    }


@pytest.mark.parametrize("services", [[WALL, WAF], [WAF, WALL]])
def test_the_order_in_the_project_file_does_not_decide_the_chain(services: list[str]) -> None:
    """The chain comes from manifest_order, not from how the services are written down."""
    component = {"name": "app", "services": services}
    assert [s.service_type.value for s in component_fronting_services(component)] == [WALL, WAF]


# ---------------------------------------------------------------------------
# The port another component reaches this one on
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("services", "expected"),
    [([], None), ([WALL], WALL_PORT), ([WAF], WAF_PORT), ([WALL, WAF], WAF_PORT)],
)
def test_the_outermost_sidecar_decides_the_reachable_port(services: list[str], expected: int | None) -> None:
    fronting = component_fronting_services({"name": "app", "services": services})
    assert (fronting[-1].front_port if fronting else None) == expected


def test_fronting_ports_names_every_claimed_port() -> None:
    assert fronting_service_ports({"name": "app", "services": [WALL, WAF]}) == {WALL_PORT, WAF_PORT}
    assert fronting_service_ports({"name": "app", "services": []}) == set()


# ---------------------------------------------------------------------------
# The contribution
# ---------------------------------------------------------------------------


def _waf_contribution(config: dict[str, Any] | None) -> ManifestContribution:
    entry: Any = WAF if config is None else {WAF: {"config": config}}
    ctx = ManifestContext(
        deployment_name="mydep",
        project_data={},
        unique_name="mydep-app",
        cluster="sandboxed-local",
        get_secret=lambda *_args, **_kwargs: None,
        component_def={"name": "app", "ports": {"inbound": [APP_PORT]}, "services": [entry]},
    )
    return get_service(ServiceType.WEB_APPLICATION_FIREWALL).contribute_manifest_context(ctx)


def test_the_defaults_are_block_and_twenty_per_second() -> None:
    sidecar = _waf_contribution(None).template_vars["web_application_firewall"]
    assert sidecar["blocking"] is True
    assert sidecar["rate_limit"] == 20
    assert sidecar["disabled_rules"] == []


def test_the_config_reaches_the_sidecar() -> None:
    sidecar = _waf_contribution({"mode": "block", "disabled-rules": [920440, 200007], "rate-limit": 5}).template_vars[
        "web_application_firewall"
    ]
    assert sidecar["blocking"] is True
    assert sidecar["disabled_rules"] == [200007, 920440]
    assert sidecar["rate_limit"] == 5
    assert sidecar["rate_limit_burst"] == 12


def test_the_revision_changes_with_the_config_and_only_with_it() -> None:
    """The sidecar reads the ConfigMap at startup only, so a changed config must roll the pod."""
    first = _waf_contribution({"rate-limit": 5}).template_vars["web_application_firewall"]["revision"]
    same = _waf_contribution({"rate-limit": 5}).template_vars["web_application_firewall"]["revision"]
    other = _waf_contribution({"rate-limit": 6}).template_vars["web_application_firewall"]["revision"]
    assert first == same
    assert first != other


# ---------------------------------------------------------------------------
# The rendered manifests
# ---------------------------------------------------------------------------

_KEYCLOAK_SECRET = SimpleNamespace(
    discovery_url="https://kc.example/realms/r/.well-known/openid-configuration",
    client_id="my-client",
)


def _variables(services: list[str], *, waf_config: dict[str, Any] | None = None) -> dict[str, Any]:
    """The template context of one component, built the way the manager builds it."""
    variables: dict[str, Any] = {
        "name": "mydep-app",
        "deployment_name": "mydep",
        "component_name": "app",
        "namespace": "rig-demo",
        "hostname": "app.example.nl",
        "project": {"name": "demo"},
        "cluster": "sandboxed-local",
        "pod_replacement_mode": "RollingUpdate",
        "imageURL": "ghcr.io/org/app:1",
        "imagePullPolicy": "IfNotPresent",
        "application_port": APP_PORT,
        "service_port": APP_PORT,
        "inbound_ports": [APP_PORT],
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
        "resources_requests_memory": "128Mi",
        "resources_requests_cpu": "10m",
        "resources_limits_memory": "256Mi",
        "resources_limits_cpu": "500m",
    }
    contributions = []
    if WALL in services:
        ctx = ManifestContext(
            deployment_name="mydep",
            project_data={"services": [WALL]},
            unique_name="mydep-app",
            cluster="sandboxed-local",
            get_secret=lambda *_args, **_kwargs: _KEYCLOAK_SECRET,
            component_def={"name": "app", "services": [WALL]},
        )
        contributions.append(get_service(ServiceType.AUTHORIZATION_WALL).contribute_manifest_context(ctx))
    if WAF in services:
        contributions.append(_waf_contribution(waf_config))
    apply_manifest_contributions(variables, contributions)
    return variables


@pytest.mark.parametrize(
    ("services", "expected_port"),
    [([], APP_PORT), ([WALL], WALL_PORT), ([WAF], WAF_PORT), ([WALL, WAF], WAF_PORT)],
)
def test_the_service_and_both_route_kinds_target_the_outermost_port(services: list[str], expected_port: int) -> None:
    variables = _variables(services)
    service = yaml.safe_load(render_template("service.yaml.jinja", variables))
    assert service["spec"]["ports"][0] == {
        "port": expected_port,
        "targetPort": expected_port,
        "protocol": "TCP",
        "name": "http",
    }
    ingress = yaml.safe_load(render_template("ingress.yaml.jinja", {**variables, "ip_whitelist": None}))
    backend = ingress["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]
    assert backend["port"] == {"number": expected_port}
    route = yaml.safe_load(
        render_template(
            "httproute.yaml.jinja",
            {
                **variables,
                "parent": {"kind": "Gateway", "name": "gw", "namespace": "envoy", "section_name": "https"},
            },
        )
    )
    assert route["spec"]["rules"][0]["backendRefs"][0]["port"] == expected_port


@pytest.mark.parametrize(
    ("services", "expected_containers"),
    [
        ([], ["app"]),
        ([WALL], ["app", "authorization-wall"]),
        ([WAF], ["app", "web-application-firewall"]),
        ([WALL, WAF], ["app", "authorization-wall", "web-application-firewall"]),
    ],
)
def test_each_case_renders_its_own_sidecars(services: list[str], expected_containers: list[str]) -> None:
    deployment = yaml.safe_load(render_template("deployment.yaml.jinja", _variables(services)))
    containers = [c["name"] for c in deployment["spec"]["template"]["spec"]["containers"]]
    assert containers == expected_containers


def test_the_sidecar_runs_on_writable_copies_of_the_image_configuration() -> None:
    """Measured on the sandbox: the image writes to /etc/nginx, /etc/modsecurity.d and
    /opt/owasp-crs, which are owned by uid 101 while the pod runs as another uid, so without
    these copies the container dies on Permission denied."""
    deployment = yaml.safe_load(render_template("deployment.yaml.jinja", _variables([WAF])))
    pod = deployment["spec"]["template"]["spec"]
    assert [c["name"] for c in pod["initContainers"]] == ["web-application-firewall-seed"]
    assert {v["name"] for v in pod["volumes"]} == {"waf-nginx", "waf-modsecurity", "waf-crs", "waf-cache", "waf-conf"}
    size_limits = {v["name"]: v["emptyDir"]["sizeLimit"] for v in pod["volumes"] if "emptyDir" in v}
    assert size_limits["waf-cache"] == "1Gi"
    sidecar = next(c for c in pod["containers"] if c["name"] == "web-application-firewall")
    assert [m["mountPath"] for m in sidecar["volumeMounts"]] == [
        "/etc/nginx",
        "/etc/modsecurity.d",
        "/opt/owasp-crs",
        "/var/cache/nginx",
    ]
    assert sidecar["securityContext"]["readOnlyRootFilesystem"] is False


def test_the_seed_and_the_sidecar_pin_the_same_image_by_digest() -> None:
    """Two templates name the image; a bump that updates only one of them would seed the
    configuration of one version into a sidecar running another."""
    deployment = yaml.safe_load(render_template("deployment.yaml.jinja", _variables([WAF])))
    pod = deployment["spec"]["template"]["spec"]
    seed = next(c for c in pod["initContainers"] if c["name"] == "web-application-firewall-seed")
    sidecar = next(c for c in pod["containers"] if c["name"] == "web-application-firewall")
    assert seed["image"] == sidecar["image"]
    assert "@sha256:" in sidecar["image"]


@pytest.mark.parametrize("doc", [FEATURE_DOC, SERVICE_HELP], ids=["feature-doc", "service-help"])
def test_no_text_promises_a_request_value_in_the_log(doc: Path) -> None:
    """The image keeps every request value out of its logs, so no text may tell a tenant to
    guard against one landing there."""
    text = doc.read_text(encoding="utf-8")
    for claim in ("hele waarde van het geraakte", "dan staat dat geheim in de log", "Matched Data"):
        assert claim not in text, f"{doc.name} still claims a request value is logged: {claim}"


def test_the_audit_log_leaves_request_bodies_and_headers_out() -> None:
    """The image default ABIJDEFHZ logs the request headers (part B) and the response headers
    (part F), so the session cookie, the Authorization header and Set-Cookie, and its
    relevant-status default fires on every 4xx of the application itself."""
    deployment = yaml.safe_load(render_template("deployment.yaml.jinja", _variables([WAF])))
    sidecar = next(
        c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == "web-application-firewall"
    )
    env = {e["name"]: e["value"] for e in sidecar["env"]}
    assert env["MODSEC_AUDIT_LOG_PARTS"] == "AHZ"
    assert env["MODSEC_AUDIT_LOG_RELEVANT_STATUS"] == "^5"


def test_the_sidecar_leaves_the_client_address_and_the_cors_headers_of_the_application_alone() -> None:
    """The image writes its own peer address into X-Real-IP and rewrites the CORS headers of the
    application on every response; both are env defaults we override."""
    deployment = yaml.safe_load(render_template("deployment.yaml.jinja", _variables([WAF])))
    sidecar = next(
        c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == "web-application-firewall"
    )
    env = {e["name"]: e["value"] for e in sidecar["env"]}
    assert env["REAL_IP_PROXY_HEADER"] == "X-Waf-Peer-Ip"
    assert env["CORS_HEADER_ACCESS_CONTROL_ALLOW_HEADERS"] == ""
    assert env["CORS_HEADER_403_ALLOW_ORIGIN"] == ""


def test_the_sidecar_never_names_a_uid_of_its_own() -> None:
    """An explicit runAsUser would be refused by the SCC on OpenShift, which assigns one per
    namespace; that is why the writable copies exist instead."""
    deployment = yaml.safe_load(render_template("deployment.yaml.jinja", _variables([WAF])))
    pod = deployment["spec"]["template"]["spec"]
    for container in [*pod["initContainers"], *pod["containers"]]:
        assert "runAsUser" not in container.get("securityContext", {}), container["name"]


def test_the_firewall_points_at_the_application_without_a_wall() -> None:
    deployment = yaml.safe_load(render_template("deployment.yaml.jinja", _variables([WAF])))
    containers = {c["name"]: c for c in deployment["spec"]["template"]["spec"]["containers"]}
    backend = next(e for e in containers["web-application-firewall"]["env"] if e["name"] == "BACKEND")
    assert backend["value"] == f"http://localhost:{APP_PORT}"


def test_the_firewall_passes_the_forwarded_scheme_and_port_through() -> None:
    """The image defaults ($scheme, $server_port) would tell the application it is on
    cleartext port 8095, which costs it Secure cookies, HSTS and https redirects."""
    deployment = yaml.safe_load(render_template("deployment.yaml.jinja", _variables([WAF])))
    containers = {c["name"]: c for c in deployment["spec"]["template"]["spec"]["containers"]}
    env = {e["name"]: e["value"] for e in containers["web-application-firewall"]["env"]}
    assert env["NGINX_X_FORWARDED_PROTO"] == "$http_x_forwarded_proto"
    assert env["NGINX_X_FORWARDED_PORT"] == "$http_x_forwarded_port"


def test_with_both_the_firewall_points_at_the_wall_and_the_wall_at_the_application() -> None:
    deployment = yaml.safe_load(render_template("deployment.yaml.jinja", _variables([WALL, WAF])))
    containers = {c["name"]: c for c in deployment["spec"]["template"]["spec"]["containers"]}
    backend = next(e for e in containers["web-application-firewall"]["env"] if e["name"] == "BACKEND")
    assert backend["value"] == f"http://localhost:{WALL_PORT}"
    assert f"--upstream=http://localhost:{APP_PORT}" in containers["authorization-wall"]["args"]


def test_the_wall_alone_still_points_at_the_application() -> None:
    """The byte-identical half: a project without the firewall renders what it did before."""
    deployment = yaml.safe_load(render_template("deployment.yaml.jinja", _variables([WALL])))
    containers = {c["name"]: c for c in deployment["spec"]["template"]["spec"]["containers"]}
    assert f"--upstream=http://localhost:{APP_PORT}" in containers["authorization-wall"]["args"]


def test_the_waker_gets_the_port_the_firewall_fronts() -> None:
    """The waker joins the component's Service, so it has to listen where the Service points.

    The emit path hands it ``variables["service_port"]`` (application.py), and
    test_the_waker_is_rendered_on_the_service_port covers the half after that; this asserts
    the value the chain leaves in that key.
    """
    assert _variables([WAF])["service_port"] == WAF_PORT
    assert _variables([WALL, WAF])["service_port"] == WAF_PORT


def _waf_configmap(waf_config: dict[str, Any] | None) -> dict[str, Any]:
    variables = _variables([WAF], waf_config=waf_config)
    return yaml.safe_load(
        render_template("sidecar-web-application-firewall.yaml.jinja", {**variables, "section": "configmap"})
    )


def test_the_disabled_rules_render_as_rule_removals() -> None:
    data = _waf_configmap({"disabled-rules": [920440, 942100]})["data"]["disabled-rules.conf"]
    assert "SecRuleRemoveById 920440" in data
    assert "SecRuleRemoveById 942100" in data


def test_without_disabled_rules_nothing_is_removed() -> None:
    data = _waf_configmap(None)["data"]["disabled-rules.conf"]
    assert "SecRuleRemoveById" not in data


def test_detect_only_logs_an_exceeded_rate_limit() -> None:
    data = _waf_configmap({"mode": "detect"})["data"]["rate-limit.conf"]
    assert "limit_req_dry_run on;" in data
    assert "rate=20r/s" in data


def test_block_enforces_the_rate_limit() -> None:
    data = _waf_configmap({"mode": "block"})["data"]["rate-limit.conf"]
    assert "limit_req_dry_run" not in data
    assert "limit_req_status 429;" in data


def test_rate_limit_zero_renders_no_zone() -> None:
    data = _waf_configmap({"rate-limit": 0})["data"]["rate-limit.conf"]
    assert "limit_req_zone" not in data


# ---------------------------------------------------------------------------
# What the config model refuses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "disabled_rules",
    [["geen getal"], [920440, 42], [-1], [1000000], [200100]],
    ids=["text", "outside-both-ranges", "negative", "above-crs", "above-image"],
)
def test_a_rule_id_outside_the_allowed_ranges_is_refused(disabled_rules: list[Any]) -> None:
    with pytest.raises(ValidationError):
        WebApplicationFirewallConfig(**{"disabled-rules": disabled_rules})


def test_both_allowed_ranges_are_accepted() -> None:
    config = WebApplicationFirewallConfig(**{"disabled-rules": [900000, 999999, 200000, 200099]})
    assert config.disabled_rules == [900000, 999999, 200000, 200099]


@pytest.mark.parametrize(
    "typed",
    [
        "920440, 911100",
        "920440 911100",
        " 920440 ,, 911100 ;\n",
        '"920440","911100"',
        ["920440", 911100],
        "920440, 920440, 911100",
    ],
    ids=["commas", "spaces", "messy", "quoted", "json-strings", "duplicate"],
)
def test_rule_ids_are_read_however_they_are_typed(typed: Any) -> None:
    """The API (the model) and the form (validator, then converter) read the same list."""
    assert WebApplicationFirewallConfig(**{"disabled-rules": typed}).disabled_rules == [920440, 911100]
    assert validate_field(WAF_DISABLED_RULES_EDITABLE, typed) == []
    assert WAF_DISABLED_RULES_EDITABLE.converter.write(typed) == [920440, 911100]


@pytest.mark.parametrize("typed", ["geen getal", "920440, 42"], ids=["no-number", "out-of-range"])
def test_the_form_refuses_what_the_api_refuses(typed: str) -> None:
    with pytest.raises(ValidationError):
        WebApplicationFirewallConfig(**{"disabled-rules": typed})
    assert validate_field(WAF_DISABLED_RULES_EDITABLE, typed)


@pytest.mark.parametrize("rate_limit", [-1, 101, "veel"], ids=["negative", "too-high", "text"])
def test_an_impossible_rate_limit_is_refused(rate_limit: Any) -> None:
    with pytest.raises(ValidationError):
        WebApplicationFirewallConfig(**{"rate-limit": rate_limit})
    assert validate_field(WAF_RATE_LIMIT_EDITABLE, rate_limit)


@pytest.mark.parametrize("rate_limit", [0, 30, 100])
def test_the_api_takes_any_rate_limit_up_to_a_hundred(rate_limit: int) -> None:
    assert WebApplicationFirewallConfig(**{"rate-limit": rate_limit}).rate_limit == rate_limit


def test_the_form_offers_the_rate_limit_choices_behind_an_empty_default() -> None:
    options = WafRateLimitOptionsProvider().get_options()
    assert options[0]["value"] == ""
    assert str(DEFAULT_RATE_LIMIT) in options[0]["label"]
    assert [int(o["value"]) for o in options[1:]] == list(RATE_LIMIT_CHOICES)


def test_a_rate_limit_the_choices_do_not_hold_is_offered_too() -> None:
    """The API takes any number up to a hundred, and the form must keep the one it finds."""
    options = WafRateLimitOptionsProvider(current_value="30").get_options()
    assert [o["label"] for o in options if o["value"] == "30"] == ["30 (eigen waarde)"]


def test_an_unknown_mode_is_refused() -> None:
    with pytest.raises(ValidationError):
        WebApplicationFirewallConfig(mode="warn")


# ---------------------------------------------------------------------------
# The guards, on the path every write comes past
# ---------------------------------------------------------------------------


def _project(component_services: list[Any], *, inbound: list[int] | None = None) -> dict[str, Any]:
    """A project whose single component carries exactly the services given."""
    return {
        "name": "demo",
        "clusters": ["sandboxed-local"],
        "users": [{"email": "a@b.nl", "role": "admin"}],
        "services": ["publish-on-web"],
        "components": [
            {
                "name": "app",
                "type": "single",
                "ports": {"inbound": inbound or [APP_PORT]},
                "services": component_services,
            }
        ],
        "deployments": [],
    }


def _firewall_errors(project_data: dict[str, Any]) -> list[str]:
    return get_service(ServiceType.WEB_APPLICATION_FIREWALL).validate_project(project_data)


def test_passthrough_tls_and_the_firewall_are_refused() -> None:
    project_data = _project([WAF, {"publish-on-web": {"config": {"tls": "passthrough"}}}])
    errors = _firewall_errors(project_data)
    assert len(errors) == 1
    assert "passthrough" in errors[0]


def test_provided_tls_and_the_firewall_are_fine() -> None:
    """With provided the router terminates TLS, so the sidecar does get a readable request."""
    project_data = _project([WAF, {"publish-on-web": {"config": {"tls": "provided", "attachment": "cert"}}}])
    assert _firewall_errors(project_data) == []


def test_passthrough_tls_without_the_firewall_is_not_this_services_business() -> None:
    project_data = _project([{"publish-on-web": {"config": {"tls": "passthrough"}}}])
    assert _firewall_errors(project_data) == []


def test_an_inbound_port_that_collides_with_the_sidecar_is_refused() -> None:
    errors = _firewall_errors(_project([WAF, "publish-on-web"], inbound=[WAF_PORT]))
    assert len(errors) == 1
    assert str(WAF_PORT) in errors[0]


def test_the_wall_port_collides_too_when_the_wall_is_there() -> None:
    errors = _firewall_errors(_project([WAF, WALL, "publish-on-web"], inbound=[WALL_PORT]))
    assert len(errors) == 1
    assert str(WALL_PORT) in errors[0]


def test_the_wall_port_is_free_without_the_wall() -> None:
    assert _firewall_errors(_project([WAF, "publish-on-web"], inbound=[WALL_PORT])) == []


@pytest.mark.asyncio
async def test_the_guards_also_refuse_a_write_straight_to_the_project_file() -> None:
    """validate_project_structure is the gate every save, reprocess and replay comes past."""
    project_data = _project([WAF, {"publish-on-web": {"config": {"tls": "passthrough"}}}])
    # A component service also has to be enrolled at project level; the wizard does that
    # itself (allows_implicit_project_selection).
    project_data["services"] = ["publish-on-web", WAF]
    with pytest.raises(ProjectIntegrityError, match="passthrough"):
        await validate_project_structure(project_data)


@pytest.mark.parametrize(("stored", "selected"), [(None, ""), (50, "50"), (30, "30"), (20, "20")])
def test_the_rate_limit_select_shows_the_stored_value(stored: int | None, selected: str) -> None:
    """A value the API set outside the choices stays selected, so saving the form keeps it."""
    config = {} if stored is None else {"rate-limit": stored}
    project = {"components": [{"name": "app", "services": [{"reference": WAF, "config": config}]}]}
    field = editable_to_form_field(materialize_wildcard_visualizer(WAF_RATE_LIMIT, 0), project)
    html = LOTCWidgetAdapter().render_select(field)
    assert [line for line in html.splitlines() if " selected" in line] == [
        next(line for line in html.splitlines() if f'<option value="{selected}"' in line)
    ]


@pytest.mark.parametrize(
    ("chosen", "stored"),
    [("0", 0), ("50", 50), ("", None)],
    ids=["no-limit", "a-choice", "the-default"],
)
@pytest.mark.asyncio
async def test_the_rate_limit_the_form_posts_is_what_lands(chosen: str, stored: int | None) -> None:
    """0 means "no limit" and has to reach the project file; empty leaves the key absent."""
    project = {
        "components": [{"name": "app", "services": [{"name": WAF, "config": {}}], "ports": {"inbound": [8080]}}],
        "services": [WAF],
    }
    submitted = {"components": [{"_services-config": [{"name": WAF, "config": {"rate-limit": chosen}}]}]}
    result, errors = await EditableFormProcessor().process_json_submission(
        submitted, [materialize_wildcard_visualizer(WAF_RATE_LIMIT, 0)], project
    )
    assert errors == {}
    assert result["components"][0]["services"][0]["config"].get("rate-limit") == stored
