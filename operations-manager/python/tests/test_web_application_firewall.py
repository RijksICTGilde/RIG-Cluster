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
from opi.services.catalog.web_application_firewall import DEFAULT_RATE_LIMIT, WAF_CONF_DIR, WAF_PORT, config_revision
from opi.services.catalog.web_application_firewall.config_model import (
    ALLOWED_RULE_RANGES,
    PROTECTED_RULE_RANGES,
    RATE_LIMIT_CHOICES,
    WebApplicationFirewallConfig,
)
from opi.services.catalog.web_application_firewall.editables import (
    WAF_DISABLED_RULES_EDITABLE,
    WAF_RATE_LIMIT_EDITABLE,
)
from opi.services.catalog.web_application_firewall.visualizers import WAF_RATE_LIMIT
from opi.services.project_validation import ProjectIntegrityError, validate_project_structure
from opi.services.registry import component_fronting_services, fronting_service_ports, get_service
from opi.services.services_enums import ServiceType
from opi.tools.crs_rule_ids import crs_version_from_dockerfile, load_snapshot
from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[3]
FEATURE_DOC = REPO_ROOT / "features/web-application-firewall.md"
SERVICE_HELP = Path(__file__).resolve().parents[1] / "opi/services/catalog/web_application_firewall/help.md"

WALL = ServiceType.AUTHORIZATION_WALL.value
WAF = ServiceType.WEB_APPLICATION_FIREWALL.value
APP_PORT = 8080
WALL_PORT = 4180

#: Our own ModSecurity rule that turns the audit log off where nothing blocks. Outside
#: the CRS ranges and outside what disabled-rules accepts, so a tenant cannot switch it back on.
AUDIT_OFF_RULE_ID = 10001

#: The request-limit rules of the image that deny, so the ones that mark a block of their own.
IMAGE_DENY_RULE_IDS = (200002, 200003, 200004, 200005, 200007)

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


def test_the_revision_changes_with_a_conf_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two of the three ConfigMap keys come from manifests/waf/, so a change there must roll the
    pod too: the sidecar reads the files at startup only."""
    config = {"port": WAF_PORT, "rate_limit": 5}
    first = config_revision(config)
    for conf in sorted(WAF_CONF_DIR.glob("*.conf")):
        (tmp_path / conf.name).write_text(conf.read_text() + "\n# changed\n")
    monkeypatch.setattr("opi.services.catalog.web_application_firewall.WAF_CONF_DIR", tmp_path)
    assert config_revision(config) != first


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
        "replicas": 1,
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


def test_the_firewall_brings_no_init_container_of_its_own() -> None:
    """The image writes its own configuration under any uid in group 0, so the seed step that
    copied /etc/nginx, /etc/modsecurity.d and /opt/owasp-crs into emptyDirs is gone. Its own
    config goes straight in, each file on a path inside a directory of the image."""
    deployment = yaml.safe_load(render_template("deployment.yaml.jinja", _variables([WAF])))
    pod = deployment["spec"]["template"]["spec"]
    assert "initContainers" not in pod
    assert {v["name"] for v in pod["volumes"]} == {"waf-cache", "waf-conf"}
    size_limits = {v["name"]: v["emptyDir"]["sizeLimit"] for v in pod["volumes"] if "emptyDir" in v}
    assert size_limits["waf-cache"] == "1Gi"
    sidecar = next(c for c in pod["containers"] if c["name"] == "web-application-firewall")
    assert [(m["mountPath"], m.get("subPath")) for m in sidecar["volumeMounts"]] == [
        ("/etc/nginx/conf.d/zad-rate-limit.conf", "rate-limit.conf"),
        ("/etc/nginx/includes/zad-front-limits.conf", "front-limits.conf"),
        ("/opt/owasp-crs/plugins/zad-disabled-rules-after.conf", "disabled-rules.conf"),
        ("/opt/owasp-crs/plugins/zad-log-only-blocked-after.conf", "log-only-blocked.conf"),
        ("/var/cache/nginx", None),
    ]
    assert sidecar["securityContext"]["readOnlyRootFilesystem"] is False
    # Group 0: only this lets the image's entrypoint write its directories under
    # a uid the pod does not pick itself (RC-565).
    assert sidecar["securityContext"]["runAsGroup"] == 0
    assert "@sha256:" in sidecar["image"]


def test_the_probes_do_not_take_a_path_of_the_application() -> None:
    """The image claims no path any more, so /healthz is the application's. nginx binds the
    port only once ModSecurity and the CRS are loaded, so the open port says the same."""
    deployment = yaml.safe_load(render_template("deployment.yaml.jinja", _variables([WAF])))
    sidecar = next(
        c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == "web-application-firewall"
    )
    for probe in ("readinessProbe", "livenessProbe"):
        assert "httpGet" not in sidecar[probe]
        assert sidecar[probe]["tcpSocket"]["port"] == WAF_PORT


@pytest.mark.parametrize("doc", [FEATURE_DOC, SERVICE_HELP], ids=["feature-doc", "service-help"])
def test_no_text_promises_a_request_value_in_the_log(doc: Path) -> None:
    """The image keeps every request value out of its logs, so no text may tell a tenant to
    guard against one landing there."""
    text = doc.read_text(encoding="utf-8")
    for claim in ("hele waarde van het geraakte", "dan staat dat geheim in de log", "Matched Data"):
        assert claim not in text, f"{doc.name} still claims a request value is logged: {claim}"


def test_the_audit_log_leaves_request_bodies_and_headers_out() -> None:
    """The image default ABIJDEFHZ logs the request headers (part B) and the response headers
    (part F), so the session cookie, the Authorization header and Set-Cookie would end up in
    the log."""
    env = _waf_env()
    assert env["MODSEC_AUDIT_LOG_PARTS"] == "AHZ"


def test_the_body_limits_keep_memory_bounded() -> None:
    """ModSecurity holds the inspected part of a body in memory, about ten times over, so
    SecRequestBodyLimit sets the memory per concurrent upload. The limit for a body without
    files stays the CRS default of 128 KB."""
    env = _waf_env()
    assert env["MODSEC_REQ_BODY_LIMIT"] == "1048576"
    assert env["MODSEC_REQ_BODY_LIMIT_ACTION"] == "ProcessPartial"
    assert "MODSEC_REQ_BODY_NOFILES_LIMIT" not in env


def test_octet_stream_is_an_allowed_content_type() -> None:
    env = _waf_env()
    allowed = env["ALLOWED_REQUEST_CONTENT_TYPE"].split()
    assert "|application/octet-stream|" in allowed
    assert "|multipart/form-data|" in allowed
    assert "|application/json|" in allowed


def test_the_access_log_of_the_image_is_off() -> None:
    """The image logs every request; only the requests the rate limit rejects are of interest,
    and that line comes from the access_log in rate-limit.conf.

    MODSEC_AUDIT_LOG_RELEVANT_STATUS is gone with it: under the anomaly threshold the phase-5
    rule turns the audit engine off, over it the record is written anyway, so the status
    decided nothing any more, and a 5xx of the application is not the firewall's business.
    """
    env = _waf_env()
    assert env["ACCESSLOG"] == "/dev/null"
    assert "MODSEC_AUDIT_LOG_RELEVANT_STATUS" not in env


def test_the_sidecar_sets_no_header_env_of_the_image_any_more() -> None:
    """The image passes every request and response header through, so an env that names a
    header would be a setting on something that no longer happens."""
    deployment = yaml.safe_load(render_template("deployment.yaml.jinja", _variables([WAF])))
    sidecar = next(
        c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == "web-application-firewall"
    )
    env = {e["name"] for e in sidecar["env"]}
    assert env.isdisjoint(
        {
            "REAL_IP_PROXY_HEADER",
            "CORS_HEADER_ACCESS_CONTROL_ALLOW_HEADERS",
            "CORS_HEADER_403_ALLOW_ORIGIN",
            "NGINX_X_FORWARDED_PROTO",
            "NGINX_X_FORWARDED_PORT",
        }
    )


def test_the_sidecar_never_names_a_uid_of_its_own() -> None:
    """An explicit runAsUser would be refused by the SCC on OpenShift, which assigns one per
    namespace; the image writes under any uid in group 0 instead."""
    deployment = yaml.safe_load(render_template("deployment.yaml.jinja", _variables([WAF])))
    for container in deployment["spec"]["template"]["spec"]["containers"]:
        assert "runAsUser" not in container.get("securityContext", {}), container["name"]


def test_the_firewall_points_at_the_application_without_a_wall() -> None:
    deployment = yaml.safe_load(render_template("deployment.yaml.jinja", _variables([WAF])))
    containers = {c["name"]: c for c in deployment["spec"]["template"]["spec"]["containers"]}
    backend = next(e for e in containers["web-application-firewall"]["env"] if e["name"] == "BACKEND")
    assert backend["value"] == f"http://localhost:{APP_PORT}"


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


def _waf_env() -> dict[str, str]:
    deployment = yaml.safe_load(render_template("deployment.yaml.jinja", _variables([WAF])))
    sidecar = next(
        c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == "web-application-firewall"
    )
    return {e["name"]: e["value"] for e in sidecar["env"]}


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
    data = _waf_configmap({"mode": "detect"})["data"]
    assert "rate=20r/s" in data["rate-limit.conf"]
    assert "limit_req_dry_run on;" in data["front-limits.conf"]
    assert "limit_conn_dry_run on;" in data["front-limits.conf"]


def test_block_enforces_the_rate_limit() -> None:
    data = _waf_configmap({"mode": "block"})["data"]["front-limits.conf"]
    assert "dry_run" not in data
    assert "limit_req_status 429;" in data
    assert "limit_conn zad_conn_per_ip 20;" in data
    assert "limit_conn_status 429;" in data


def test_the_limits_apply_only_in_front_of_modsecurity() -> None:
    """At http level the limits would also apply in the ModSecurity server behind the front
    server, and count every request twice."""
    data = _waf_configmap({"mode": "block"})["data"]["rate-limit.conf"]
    assert "limit_req " not in data
    assert "limit_conn " not in data


def test_rate_limit_zero_renders_no_zone() -> None:
    data = _waf_configmap({"rate-limit": 0})["data"]
    assert "limit_req_zone" not in data["rate-limit.conf"]
    assert "limit_conn_zone" not in data["rate-limit.conf"]
    assert "limit_" not in data["front-limits.conf"]


@pytest.mark.parametrize("mode", ["block", "detect"])
@pytest.mark.parametrize("rate_limit", [0, 20])
def test_only_a_rate_limited_request_reaches_the_access_log(mode: str, rate_limit: int) -> None:
    """Without a rate limit both statuses are empty, so the map yields 0 and nothing is
    logged; with one, only a REJECTED (in detect REJECTED_DRY_RUN) gives a line."""
    data = _waf_configmap({"mode": mode, "rate-limit": rate_limit})["data"]["rate-limit.conf"]
    assert 'map "$limit_req_status $limit_conn_status" $zad_rate_limited {' in data
    assert "~REJECTED  1;" in data
    assert "access_log /dev/stdout main if=$zad_rate_limited;" in data


def test_a_request_no_rule_blocked_leaves_no_audit_record() -> None:
    """RelevantOnly writes a record for every CRS hit, also under the anomaly threshold. The
    rule in phase 5 turns the audit engine off when neither score reaches its threshold."""
    data = _waf_configmap(None)["data"]["log-only-blocked.conf"]
    assert f"id:{AUDIT_OFF_RULE_ID},phase:5,pass,nolog,chain" in data
    assert "ctl:auditEngine=Off" in data
    assert "TX:BLOCKING_INBOUND_ANOMALY_SCORE" in data
    assert "TX:BLOCKING_OUTBOUND_ANOMALY_SCORE" in data


def test_a_block_of_the_image_itself_keeps_its_audit_record() -> None:
    """The request-limit rules of the image deny without touching an anomaly score, so the
    third link of the chain lets their record through. SecRuleUpdateActionById replaces the
    disruptive action, so every line restates the deny the rule has."""
    data = _waf_configmap(None)["data"]["log-only-blocked.conf"]
    for rule_id in IMAGE_DENY_RULE_IDS:
        status = "" if rule_id in (200004, 200005) else ",status:400"
        assert f'SecRuleUpdateActionById {rule_id} "deny{status},setvar:tx.zad_blocked=1"' in data
    assert '&TX:ZAD_BLOCKED "@eq 0"' in data


def test_the_audit_off_rule_is_outside_what_disabled_rules_accepts() -> None:
    """A tenant that could switch the rule off would get the noise back for its component."""
    assert not any(low <= AUDIT_OFF_RULE_ID <= high for low, high in ALLOWED_RULE_RANGES)
    assert all(any(low <= r <= high for low, high in ALLOWED_RULE_RANGES) for r in IMAGE_DENY_RULE_IDS)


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
    """902000 instead of the low bound of the CRS range: 900000 carries the CRS setup."""
    config = WebApplicationFirewallConfig(**{"disabled-rules": [902000, 999999, 200000, 200099]})
    assert config.disabled_rules == [902000, 999999, 200000, 200099]


@pytest.mark.parametrize(
    "rule_id",
    [949110, 959100, 901100, 900110, 980170, 900000],
    ids=["inbound-blocking", "outbound-blocking", "initialization", "crs-setup", "correlation", "the-low-bound"],
)
def test_a_rule_that_carries_the_blockade_cannot_be_switched_off(rule_id: int) -> None:
    """Switching one of these off switches block off without saying so."""
    with pytest.raises(ValidationError, match=str(rule_id)):
        WebApplicationFirewallConfig(**{"disabled-rules": [rule_id]})
    assert validate_field(WAF_DISABLED_RULES_EDITABLE, str(rule_id))


@pytest.mark.parametrize("rule_id", [941100, 920350, 905100, 200002])
def test_a_detection_rule_and_a_request_limit_stay_switchable(rule_id: int) -> None:
    """The way out of a false positive: switching 905 off only makes the firewall stricter."""
    assert WebApplicationFirewallConfig(**{"disabled-rules": [rule_id]}).disabled_rules == [rule_id]
    assert validate_field(WAF_DISABLED_RULES_EDITABLE, str(rule_id)) == []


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


@pytest.mark.asyncio
async def test_a_project_file_that_switches_the_blockade_off_is_refused() -> None:
    """Also on a reprocess: a file that came in over git is judged by the same chokepoint."""
    project_data = _project([{WAF: {"config": {"disabled-rules": [949110]}}}, "publish-on-web"])
    project_data["services"] = ["publish-on-web", WAF]
    with pytest.raises(ProjectIntegrityError, match="949110") as refusal:
        await validate_project_structure(project_data)
    assert "app" in str(refusal.value)


# ---------------------------------------------------------------------------
# The protected ranges against the CRS of the pinned image
# ---------------------------------------------------------------------------

#: The CRS files that carry the blocking decision or set the CRS up, so the ones whose ids
#: the protected ranges have to cover.
BLOCKADE_FILE_PREFIXES = ("crs-setup.conf", "REQUEST-901-", "REQUEST-949-", "RESPONSE-959-", "RESPONSE-980-")


def _is_protected(rule_id: int) -> bool:
    return any(low <= rule_id <= high for low, high in PROTECTED_RULE_RANGES)


def _snapshot_files() -> dict[str, list[int]]:
    files = load_snapshot()["files"]
    assert isinstance(files, dict)
    return files


def test_the_snapshot_is_the_crs_of_the_pinned_image() -> None:
    """A new WAF_VERSION needs a new snapshot: task waf-crs-rule-ids."""
    assert load_snapshot()["crs_version"] == crs_version_from_dockerfile()


def test_every_rule_that_carries_the_blockade_falls_in_a_protected_range() -> None:
    outside = {
        name: [rule_id for rule_id in ids if not _is_protected(rule_id)]
        for name, ids in _snapshot_files().items()
        if name.startswith(BLOCKADE_FILE_PREFIXES)
    }
    assert {name: ids for name, ids in outside.items() if ids} == {}


def test_no_detection_rule_falls_in_a_protected_range() -> None:
    """A protected detection rule would take a tenant's way out of a false positive away."""
    detection = {name: ids for name, ids in _snapshot_files().items() if not name.startswith(BLOCKADE_FILE_PREFIXES)}
    assert 941100 in detection["REQUEST-941-APPLICATION-ATTACK-XSS.conf"]
    protected = {name: [rule_id for rule_id in ids if _is_protected(rule_id)] for name, ids in detection.items()}
    assert {name: ids for name, ids in protected.items() if ids} == {}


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
