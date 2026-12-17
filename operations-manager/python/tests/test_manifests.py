"""Tests for opi.generation.manifests module.

Focuses on: rendering real project templates, verifying generated file content,
file categorization logic, namespace prefix resolution, and kustomization
file assembly with correct resources/generators/namespace.
"""

import glob
import os
from unittest.mock import patch

import pytest
from jinja2 import UndefinedError
from opi.generation.manifests import ManifestGenerator, cmp_env_rejection, render_template
from opi.services.sidecars import declared_sidecar_resources
from ruamel.yaml import YAML
from tests.platform_image_fixtures import TEST_IMAGES

MANIFESTS_DIR = os.path.join(os.path.dirname(__file__), "..", "manifests")

#: Keycloak's eigen standaard voor een access token. Projectrealms krijgen geen andere
#: waarde (``create_realm`` zet er geen), dus dit is de grens waar de cookie-vlaggen van
#: de authorization wall zich naar moeten verhouden.
KEYCLOAK_ACCESS_TOKEN_S = 300


def _duur_in_seconden(duur: str) -> int:
    """Een Go-duur zoals oauth2-proxy die leest: ``3m``, ``10h``, ``30s``."""
    eenheden = {"s": 1, "m": 60, "h": 3600}
    return int(duur[:-1]) * eenheden[duur[-1]]


class TestDuurInSeconden:
    @pytest.mark.parametrize(("duur", "seconden"), [("30s", 30), ("3m", 180), ("10h", 36000)])
    def test_elke_eenheid_die_oauth2_proxy_leest(self, duur: str, seconden: int) -> None:
        """De ordeningsgrendel hieronder vergelijkt deze getallen, dus ze moeten kloppen."""
        assert _duur_in_seconden(duur) == seconden


class TestCmpEnvRejection:
    """Rechtstreeks op ``cmp_env_rejection``: het schema blokkeert een ongeldige sleutel al
    bij het opslaan, dus die tak van de functie wordt via de schrijfkant niet geraakt
    (``tests/test_helmfile_env_vars_decrypt.py`` dekt de gereserveerde naam en het
    regeleinde na ontsleuteling, beide via de echte processtap)."""

    def test_een_gewoon_paar_mag(self) -> None:
        assert cmp_env_rejection("ENVIRONMENT", "production") is None

    def test_een_sleutel_die_geen_variabelenaam_is_wordt_geweigerd(self) -> None:
        rejection = cmp_env_rejection("1FOUT", "waarde")

        assert rejection is not None
        assert "1FOUT" in rejection

    def test_een_gereserveerde_sleutel_wordt_geweigerd(self) -> None:
        rejection = cmp_env_rejection("ARGOCD_APP_NAMESPACE", "waarde")

        assert rejection is not None
        assert "reserved" in rejection

    def test_een_waarde_met_regeleinde_wordt_geweigerd(self) -> None:
        rejection = cmp_env_rejection("MELDING", "eerste\nARGOCD_APP_NAMESPACE=kaper")

        assert rejection is not None
        assert "newline" in rejection

    def test_de_melding_noemt_nooit_de_waarde(self) -> None:
        """De waarde is configuratie van de tenant en kan een secret zijn."""
        rejection = cmp_env_rejection("MELDING", "geheime-waarde\nmet-tweede-regel")

        assert "geheime-waarde" not in rejection


@pytest.fixture
def generator():
    return ManifestGenerator()


@pytest.fixture
def yaml_loader():
    return YAML()


class TestRenderRealTemplates:
    """Render actual project templates to catch variable name mismatches and Jinja2 syntax errors."""

    def test_namespace_template(self):
        result = render_template("namespace.yaml.jinja", {"namespace": "rig-myproject"})
        yaml = YAML()
        doc = yaml.load(result)
        assert doc["kind"] == "Namespace"
        assert doc["metadata"]["name"] == "rig-myproject"
        assert doc["metadata"]["labels"]["created-by"] == "operations-manager"

    def test_service_template(self):
        result = render_template(
            "service.yaml.jinja",
            {
                "name": "web",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "application_port": 8080,
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        assert doc["kind"] == "Service"
        assert doc["metadata"]["name"] == "web"
        assert doc["spec"]["selector"]["app"] == "web"
        assert doc["spec"]["ports"][0]["targetPort"] == 8080
        # service_port defaults to 80 via Jinja2 default filter
        assert doc["spec"]["ports"][0]["port"] == 80

    def test_service_template_extra_ports(self):
        result = render_template(
            "service.yaml.jinja",
            {
                "name": "test-mgzmgr",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "service_port": 8443,
                "application_port": 8443,
                "inbound_ports": [8443, 9443, 9444],
            },
        )
        ports = YAML().load(result)["spec"]["ports"]
        # Primary (ingress) port plus one Service port per extra inbound port, all 1-to-1 and named.
        assert [(p["port"], p["targetPort"], p["name"]) for p in ports] == [
            (8443, 8443, "http"),
            (9443, 9443, "p9443"),
            (9444, 9444, "p9444"),
        ]

    def test_service_template_single_port_unchanged(self):
        result = render_template(
            "service.yaml.jinja",
            {"name": "api", "namespace": "rig-proj", "project": {"name": "myproj"}, "application_port": 80},
        )
        ports = YAML().load(result)["spec"]["ports"]
        assert len(ports) == 1
        assert ports[0]["name"] == "http"

    def test_deployment_template_local_cluster(self):
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "api",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 3000,
                "imageURL": "registry.example.com/app:latest",
                "imagePullPolicy": "Always",
                "cluster": "local",
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        assert doc["kind"] == "Deployment"
        assert doc["metadata"]["name"] == "api"
        assert doc["spec"]["strategy"]["type"] == "RollingUpdate"
        # Local cluster should have explicit runAsUser
        pod_sec = doc["spec"]["template"]["spec"]["securityContext"]
        assert pod_sec["runAsUser"] == 1001

    def test_deployment_template_non_local_cluster(self):
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "api",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "Recreate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 3000,
                "imageURL": "registry.example.com/app:latest",
                "imagePullPolicy": "IfNotPresent",
                "cluster": "production",
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        pod_sec = doc["spec"]["template"]["spec"]["securityContext"]
        # Non-local cluster should NOT have explicit runAsUser (OpenShift SCCs assign it)
        assert "runAsUser" not in pod_sec
        assert pod_sec["runAsNonRoot"] is True

    def test_deployment_template_probe_none_omits_all_probes(self):
        """scheme=none renders no startup/liveness/readiness probes at all."""
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "api",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 8443,
                "imageURL": "registry.example.com/app:latest",
                "imagePullPolicy": "Always",
                "cluster": "production",
                "probe_scheme": "none",
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        container = doc["spec"]["template"]["spec"]["containers"][0]
        assert "startupProbe" not in container
        assert "livenessProbe" not in container
        assert "readinessProbe" not in container

    def test_deployment_template_probe_default_is_tcp(self):
        """No probe_scheme (default) still renders tcpSocket probes on the app port."""
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "api",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 3000,
                "imageURL": "registry.example.com/app:latest",
                "imagePullPolicy": "Always",
                "cluster": "production",
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        container = doc["spec"]["template"]["spec"]["containers"][0]
        assert container["startupProbe"]["tcpSocket"]["port"] == 3000
        assert container["readinessProbe"]["tcpSocket"]["port"] == 3000

    def test_deployment_template_http_probe_targets_probe_port_and_paths(self):
        """An http probe (health-check service) probes probe_port, not the application
        port, and renders the configured liveness/readiness paths + HTTP scheme."""
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "dirmgr",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                # Functional mTLS port; the probe must NOT target this one.
                "application_port": 8443,
                "inbound_ports": [8443],
                "imageURL": "registry.example.com/app:latest",
                "imagePullPolicy": "Always",
                "cluster": "production",
                "probe_scheme": "http",
                "probe_port": 8080,
                "probe_liveness_path": "/health/live",
                "probe_readiness_path": "/health/ready",
            },
        )
        container = YAML().load(result)["spec"]["template"]["spec"]["containers"][0]
        assert container["startupProbe"]["httpGet"] == {
            "port": 8080,
            "path": "/health/live",
            "scheme": "HTTP",
        }
        assert container["livenessProbe"]["httpGet"]["port"] == 8080
        assert container["livenessProbe"]["httpGet"]["path"] == "/health/live"
        assert container["readinessProbe"]["httpGet"]["port"] == 8080
        assert container["readinessProbe"]["httpGet"]["path"] == "/health/ready"

    def test_deployment_template_probe_port_falls_back_to_application_port(self):
        """With an http scheme but no probe_port, the probe falls back to the app port
        and paths fall back to '/' (a half-filled health-check config)."""
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "api",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 3000,
                "inbound_ports": [3000],
                "imageURL": "registry.example.com/app:latest",
                "imagePullPolicy": "Always",
                "cluster": "production",
                "probe_scheme": "http",
                "probe_port": None,
            },
        )
        container = YAML().load(result)["spec"]["template"]["spec"]["containers"][0]
        assert container["livenessProbe"]["httpGet"]["port"] == 3000
        assert container["livenessProbe"]["httpGet"]["path"] == "/"
        assert container["readinessProbe"]["httpGet"]["path"] == "/"

    def test_deployment_template_probe_port_with_yaml_injection_neutralized(self):
        """A hostile string probe_port (reachable only via a direct git commit, which
        skips the pydantic int guard) is rendered as a quoted scalar and cannot inject
        sibling pod-spec keys. tojson at the render sink is the defence, independent of
        which validation path the project file took."""
        malicious_port = '8080\n          command: ["/bin/sh", "-c", "curl evil"]\n          x: "'
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "dirmgr",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 8443,
                "inbound_ports": [8443],
                "imageURL": "registry.example.com/app:latest",
                "imagePullPolicy": "Always",
                "cluster": "production",
                "probe_scheme": "http",
                "probe_port": malicious_port,
                "probe_liveness_path": "/health/live",
                "probe_readiness_path": "/health/ready",
            },
        )
        container = YAML().load(result)["spec"]["template"]["spec"]["containers"][0]
        # The forged key never lands as a container-level sibling: the whole hostile
        # value is confined to the httpGet.port scalar.
        assert "command" not in container
        assert container["startupProbe"]["httpGet"]["port"] == malicious_port
        assert set(container["startupProbe"]["httpGet"]) == {"port", "path", "scheme"}

    def test_deployment_template_container_ports_lists_all_inbound(self):
        """The Deployment declares a containerPort for every inbound port (first named http)."""
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "mgr",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 8443,
                "inbound_ports": [8443, 9443, 9444],
                "imageURL": "registry.example.com/app:latest",
                "imagePullPolicy": "Always",
                "cluster": "production",
            },
        )
        container = YAML().load(result)["spec"]["template"]["spec"]["containers"][0]
        assert [(p["containerPort"], p["name"]) for p in container["ports"]] == [
            (8443, "http"),
            (9443, "p9443"),
            (9444, "p9444"),
        ]

    def test_deployment_template_no_inbound_ports_omits_ports_and_probes(self):
        """A port-less component gets no containerPort block and no probes."""
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "worker",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": None,
                "inbound_ports": [],
                "probe_scheme": "none",
                "imageURL": "registry.example.com/app:latest",
                "imagePullPolicy": "Always",
                "cluster": "production",
            },
        )
        container = YAML().load(result)["spec"]["template"]["spec"]["containers"][0]
        assert "ports" not in container
        assert "startupProbe" not in container
        assert "livenessProbe" not in container
        assert "readinessProbe" not in container

    def test_deployment_template_sandbox_respects_security_override(self):
        """Per-component ``security`` block overrides 1001 defaults on sandbox/local."""
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "api",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 3000,
                "imageURL": "registry.example.com/app:latest",
                "imagePullPolicy": "Always",
                "cluster": "sandboxed-local",
                "security": {"runAsUser": 999, "runAsGroup": 999, "fsGroup": 999},
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        pod_sec = doc["spec"]["template"]["spec"]["securityContext"]
        assert pod_sec["runAsUser"] == 999
        assert pod_sec["runAsGroup"] == 999
        assert pod_sec["fsGroup"] == 999
        assert pod_sec["runAsNonRoot"] is True

    def test_deployment_template_sandbox_partial_security_override(self):
        """Only ``runAsUser`` overridden; other two fall back to 1001."""
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "api",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 3000,
                "imageURL": "registry.example.com/app:latest",
                "imagePullPolicy": "Always",
                "cluster": "sandboxed-local",
                "security": {"runAsUser": 999, "runAsGroup": None, "fsGroup": None},
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        pod_sec = doc["spec"]["template"]["spec"]["securityContext"]
        assert pod_sec["runAsUser"] == 999
        assert pod_sec["runAsGroup"] == 1001
        assert pod_sec["fsGroup"] == 1001

    def test_deployment_template_sandbox_without_security_keeps_1001_defaults(self):
        """Sandbox renders unchanged (1001/1001/1001) when no override is supplied."""
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "api",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 3000,
                "imageURL": "registry.example.com/app:latest",
                "imagePullPolicy": "Always",
                "cluster": "sandboxed-local",
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        pod_sec = doc["spec"]["template"]["spec"]["securityContext"]
        assert pod_sec["runAsUser"] == 1001
        assert pod_sec["runAsGroup"] == 1001
        assert pod_sec["fsGroup"] == 1001

    def test_deployment_template_production_ignores_security_override(self):
        """odcn-production must NOT emit runAsUser even when an override is passed.

        On OpenShift the SCC admission controller assigns the UID; emitting a
        fixed runAsUser would conflict and break production deployments.
        """
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "api",
                "namespace": "rig-prd-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 3000,
                "imageURL": "registry.example.com/app:latest",
                "imagePullPolicy": "IfNotPresent",
                "cluster": "odcn-production",
                "security": {"runAsUser": 999, "runAsGroup": 999, "fsGroup": 999},
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        pod_sec = doc["spec"]["template"]["spec"]["securityContext"]
        assert "runAsUser" not in pod_sec
        assert "runAsGroup" not in pod_sec
        assert "fsGroup" not in pod_sec
        assert pod_sec["runAsNonRoot"] is True

    def test_deployment_template_without_command_omits_field(self):
        """No ``command`` variable supplied => no ``command:`` key in container spec."""
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "api",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 3000,
                "imageURL": "registry.example.com/app:latest",
                "imagePullPolicy": "Always",
                "cluster": "local",
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        container = doc["spec"]["template"]["spec"]["containers"][0]
        assert "command" not in container

    def test_deployment_template_with_command_emits_list(self):
        """A non-empty ``command`` list renders as a YAML list under containers[0]."""
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "api",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 3000,
                "imageURL": "registry.example.com/app:latest",
                "imagePullPolicy": "Always",
                "cluster": "local",
                "command": ["sh", "-c", "exec /app/bin/web"],
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        container = doc["spec"]["template"]["spec"]["containers"][0]
        assert container["command"] == ["sh", "-c", "exec /app/bin/web"]

    def test_deployment_template_command_empty_list_omits_field(self):
        """Defensive: even if ``command: []`` slips through, no empty list is emitted.

        The Jinja2 truthiness check (`{% if command %}`) treats `[]` as false.
        Pydantic/JSON-schema reject the empty list earlier, but template should
        not crash or emit ``command: []`` if a caller passes it directly.
        """
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "api",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 3000,
                "imageURL": "registry.example.com/app:latest",
                "imagePullPolicy": "Always",
                "cluster": "local",
                "command": [],
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        container = doc["spec"]["template"]["spec"]["containers"][0]
        assert "command" not in container

    def test_deployment_template_command_with_special_chars_is_quoted(self):
        """``tojson`` filter must safely quote items containing YAML metachars."""
        tricky = ['echo "hello: world"', "exec /app"]
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "api",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 3000,
                "imageURL": "registry.example.com/app:latest",
                "imagePullPolicy": "Always",
                "cluster": "local",
                "command": tricky,
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        container = doc["spec"]["template"]["spec"]["containers"][0]
        assert container["command"] == tricky

    def test_deployment_template_with_env_vars(self):
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "api",
                "namespace": "ns",
                "project": {"name": "p"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "now",
                "application_port": 8080,
                "imageURL": "img:v1",
                "imagePullPolicy": "Always",
                "cluster": "local",
                "env_vars": {"DATABASE_URL": "postgres://localhost/db", "DEBUG": "true"},
            },
        )
        assert "DATABASE_URL" in result
        assert "postgres://localhost/db" in result

    def test_ingress_template_with_tls(self):
        result = render_template(
            "ingress.yaml.jinja",
            {
                "name": "web-ingress",
                "hostname": "app.example.com",
                "enable_tls": True,
                "cluster_issuer": "letsencrypt-prod",
                "tls_secret_name": "app-tls",
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        assert doc["spec"]["rules"][0]["host"] == "app.example.com"
        assert doc["spec"]["tls"] is not None
        assert "hsts" in result.lower()

    def test_ingress_template_with_rewrite_root(self):
        """Rewrite to / should add HAProxy and NGINX rewrite annotations."""
        result = render_template(
            "ingress.yaml.jinja",
            {
                "name": "web-ingress",
                "hostname": "app.example.com",
                "path": "/kader",
                "rewrite": "/",
                "enable_tls": False,
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        annotations = doc["metadata"]["annotations"]
        # HAProxy rewrite
        assert annotations["haproxy.router.openshift.io/rewrite-target"] == "/"
        # NGINX rewrite rule in configuration-snippet
        snippet = annotations["nginx.ingress.kubernetes.io/configuration-snippet"]
        assert 'rewrite "^/kader' in snippet
        assert "break;" in snippet
        # Path should remain unchanged
        assert doc["spec"]["rules"][0]["http"]["paths"][0]["path"] == "/kader"
        assert doc["spec"]["rules"][0]["http"]["paths"][0]["pathType"] == "Prefix"

    def test_ingress_template_with_rewrite_nonroot(self):
        """Rewrite to a non-root path should use that as the rewrite base."""
        result = render_template(
            "ingress.yaml.jinja",
            {
                "name": "web-ingress",
                "hostname": "app.example.com",
                "path": "/old-prefix",
                "rewrite": "/new-prefix",
                "enable_tls": False,
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        annotations = doc["metadata"]["annotations"]
        assert annotations["haproxy.router.openshift.io/rewrite-target"] == "/new-prefix"
        snippet = annotations["nginx.ingress.kubernetes.io/configuration-snippet"]
        assert 'rewrite "^/old-prefix' in snippet
        assert "/new-prefix/$1" in snippet

    def test_ingress_template_without_rewrite(self):
        """When rewrite is not set, no rewrite annotations should appear."""
        result = render_template(
            "ingress.yaml.jinja",
            {
                "name": "web-ingress",
                "hostname": "app.example.com",
                "enable_tls": False,
            },
        )
        assert "rewrite-target" not in result
        assert "rewrite " not in result.split("configuration-snippet")[1].split("more_set_headers")[0]

    def test_ingress_template_without_tls(self):
        result = render_template(
            "ingress.yaml.jinja",
            {
                "name": "web-ingress",
                "hostname": "app.example.com",
                "enable_tls": False,
            },
        )
        assert "tls:" not in result
        # HSTS annotations should not appear without TLS
        assert "hsts_header" not in result

    def test_ingress_template_with_external_dns_target(self):
        """When external_dns_target is set, the matching annotation is rendered."""
        result = render_template(
            "ingress.yaml.jinja",
            {
                "name": "web-ingress",
                "hostname": "myproject.rijksapp.nl",
                "enable_tls": True,
                "cluster_issuer": "letsencrypt-prod",
                "tls_secret_name": "app-tls",
                "external_dns_target": "router.rijksapp.nl",
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        assert doc["metadata"]["annotations"]["external-dns.alpha.kubernetes.io/target"] == "router.rijksapp.nl"

    def test_ingress_template_without_external_dns_target(self):
        """When external_dns_target is absent, no annotation is rendered."""
        result = render_template(
            "ingress.yaml.jinja",
            {
                "name": "web-ingress",
                "hostname": "app.example.com",
                "enable_tls": False,
            },
        )
        assert "external-dns.alpha.kubernetes.io/target" not in result

    def test_network_policy_template(self):
        result = render_template(
            "network-policy.yaml.jinja",
            {
                "name": "allow-web",
                "namespace": "rig-proj",
                "from_selector": {"namespace": "ingress-nginx", "pod_labels": {}},
                "ports": [8080, 443],
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        assert doc["kind"] == "NetworkPolicy"
        # podSelector should be empty dict when not provided
        assert doc["spec"]["podSelector"] == {}
        ingress = doc["spec"]["ingress"][0]
        assert ingress["from"] == [
            {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "ingress-nginx"}}}
        ]
        assert len(ingress["ports"]) == 2
        assert ingress["ports"][0]["port"] == 8080

    def test_network_policy_template_eist_een_bron(self):
        """Zonder from_selector mag er geen policy uitkomen: die zou elke bron toelaten."""
        with pytest.raises(UndefinedError):
            render_template(
                "network-policy.yaml.jinja",
                {"name": "allow-web", "namespace": "rig-proj", "ports": [8080]},
            )

    def test_generic_secret_template(self):
        result = render_template(
            "generic-secret.yaml.to-sops.jinja",
            {
                "name": "db-credentials",
                "namespace": "rig-proj",
                "secret_pairs": {"username": "admin", "password": "s3cret"},
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        assert doc["kind"] == "Secret"
        assert doc["stringData"]["username"] == "admin"
        assert doc["stringData"]["password"] == "s3cret"

    def test_generic_secret_has_replace_sync_option(self):
        """Secrets must be Replace-synced so stale keys (e.g. from a renamed
        alias) drop out instead of accumulating across renders."""
        result = render_template(
            "generic-secret.yaml.to-sops.jinja",
            {"name": "s", "namespace": "ns", "secret_pairs": {"k": "v"}},
        )
        yaml = YAML()
        doc = yaml.load(result)
        assert doc["metadata"]["annotations"]["argocd.argoproj.io/sync-options"] == "Replace=true"

    def test_generic_secret_empty_value(self):
        """An empty string stays an empty string instead of becoming YAML null."""
        pairs = {"key": ""}
        result = render_template(
            "generic-secret.yaml.to-sops.jinja",
            {"name": "s", "namespace": "ns", "secret_pairs": pairs},
        )
        yaml = YAML()
        doc = yaml.load(result)
        assert doc["stringData"] == pairs

    def test_generic_secret_multiline_value(self):
        """A multiline value comes back byte-identical, trailing newline or not.

        No longer a literal block scalar: that form needs one fixed chomping indicator,
        and whichever one it picks gives some values a trailing newline they never had.
        """
        pairs = {
            "cert": "-----BEGIN CERT-----\nABC123\n-----END CERT-----",
            "trailing_newline": "regel1\nregel2\n",
            "leading_space": "  regel1\nregel2",
        }
        result = render_template(
            "generic-secret.yaml.to-sops.jinja",
            {"name": "s", "namespace": "ns", "secret_pairs": pairs},
        )
        yaml = YAML()
        doc = yaml.load(result)
        assert doc["stringData"] == pairs

    def test_generic_secret_backslash_value(self):
        """Values with a backslash (passwords, connection strings) must be
        JSON-escaped before quoting; a naive "..." wrap turns them into
        invalid YAML escapes and SOPS refuses to encrypt the file
        ("found unknown escape character")."""
        pairs = {
            "password": r"p@\ssw\d",  # invalid YAML escapes \s and \d
            "windows_path": r"C:\Apps\rig",  # \U is a YAML escape prefix expecting hex
            "quote_and_backslash": 'q"\\c',  # both triggers at once
        }
        result = render_template(
            "generic-secret.yaml.to-sops.jinja",
            {"name": "s", "namespace": "ns", "secret_pairs": pairs},
        )
        yaml = YAML()
        doc = yaml.load(result)
        assert doc["stringData"] == pairs

    def test_generic_secret_carriage_return_value(self):
        """Inside a quoted scalar YAML folds a lone carriage return into a space.
        Unescaped it fails silently: the pod gets a different value than the user
        typed, with nothing in the log."""
        pairs = {"folded": "regel1\rregel2", "trailing": "eind\r"}
        result = render_template(
            "generic-secret.yaml.to-sops.jinja",
            {"name": "s", "namespace": "ns", "secret_pairs": pairs},
        )
        yaml = YAML()
        doc = yaml.load(result)
        assert doc["stringData"] == pairs

    def test_generic_secret_astral_character_value(self):
        """``| tojson`` writes an astral character as a surrogate pair, which SOPS
        rejects outright ("found invalid Unicode character escape code") -- the same
        aborted deployment as an unescaped backslash, one encoding layer down."""
        pairs = {"emoji": "sleutel-\U0001f511", "euro": "prijs-\u20ac"}
        result = render_template(
            "generic-secret.yaml.to-sops.jinja",
            {"name": "s", "namespace": "ns", "secret_pairs": pairs},
        )
        assert "\\ud83d" not in result, "surrogate pair leaked into the manifest"
        yaml = YAML()
        doc = yaml.load(result)
        assert doc["stringData"] == pairs

    @pytest.mark.parametrize(
        "value",
        [
            "gewoon-wachtwoord",
            r"C:\Apps\rig",
            r"^\d{4}\s+[a-z]",
            'quote"in"waarde',
            'beide"en\\',
            "regel1\rregel2",
            "tab\there",
            "wachtwoord ",
            " voorloopspatie",
            "unicode-\u00e9\u00e9n-\u20ac",
            "sleutel-\U0001f511",
            "a\u2028b",
            "a\u0085b",
            "a: b #geen commentaar",
            "0755",
            "true",
            "~",
            "*",
            "x" * 500,
        ],
    )
    def test_generic_secret_value_round_trips(self, value):
        """Whatever a tenant puts in an env var must come out of the manifest byte for
        byte. This sweep is the durable detector: it fails on any quoting scheme that
        drops, folds or re-encodes a legal value instead of escaping it."""
        result = render_template(
            "generic-secret.yaml.to-sops.jinja",
            {"name": "s", "namespace": "ns", "secret_pairs": {"k": value}},
        )
        yaml = YAML()
        assert yaml.load(result)["stringData"]["k"] == value

        # One key per line: a folded scalar rewrites runs of whitespace, so a wrapped
        # long value would round-trip here but change once YAML folding kicks in.
        body = result.split("stringData:\n", 1)[1]
        assert len(body.strip("\n").split("\n")) == 1

    def test_deployment_template_with_authorization_wall_sidecar(self):
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "web",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 8080,
                "imageURL": "registry.example.com/static-site:latest",
                "imagePullPolicy": "Always",
                "cluster": "local",
                "hostname": "app.example.com",
                "sidecars": ["authorization-wall"],
                "sidecar_resources": declared_sidecar_resources("authorization-wall"),
                "authorization_wall": {
                    "issuer_url": "https://keycloak.example.com/realms/test",
                    "client_id": "my-client",
                    "keycloak_secret_name": "web-keycloak",
                    "cookie_secret_name": "web-oauth2-cookie",
                },
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        containers = doc["spec"]["template"]["spec"]["containers"]
        assert len(containers) == 2
        app_container = containers[0]
        sidecar = containers[1]
        assert app_container["name"] == "app"
        assert sidecar["name"] == "authorization-wall"
        assert sidecar["image"] == TEST_IMAGES["oauth2-proxy"]
        assert sidecar["ports"][0]["containerPort"] == 4180
        # Verify OIDC args
        args = sidecar["args"]
        assert "--provider=oidc" in args
        assert "--oidc-issuer-url=https://keycloak.example.com/realms/test" in args
        assert "--client-id=my-client" in args
        assert "--upstream=http://localhost:8080" in args
        # De inlogkaart blijft: hij is het enige dat --banner rendert. Doorsturen naar
        # Keycloak is een aparte afweging, zie de futures-doc over het tussenscherm.
        assert "--skip-provider-button=false" in args
        assert "--custom-templates-dir=/etc/oauth2-proxy/templates" in args
        assert not any(arg.startswith("--banner=") for arg in args)
        # Cookie-instellingen expliciet: zie de template voor het waarom per vlag.
        assert "--cookie-samesite=lax" in args
        assert "--cookie-expire=10h" in args
        assert "--cookie-refresh=3m" in args
        # De ORDENING is wat de storing wegneemt, niet de getallen zelf. Wat er omvalt als
        # ze omgaat staat in features/authorization-wall.md, gemeten in
        # tests/integration/test_authorization_wall_proxy.py.
        refresh_s = _duur_in_seconden(next(a for a in args if a.startswith("--cookie-refresh=")).split("=", 1)[1])
        expire_s = _duur_in_seconden(next(a for a in args if a.startswith("--cookie-expire=")).split("=", 1)[1])
        assert refresh_s < KEYCLOAK_ACCESS_TOKEN_S < expire_s
        # Parallelle aanvragen mogen elkaars inlogpoging niet overschrijven.
        assert "--cookie-csrf-per-request=true" in args
        # Hoort bij skip-provider-button: een fetch() krijgt een 401, geen redirect.
        # Enkelvoud: de CLI-vlag heet --api-route, alleen de config-key is api_routes.
        # Een onbekende vlag laat oauth2-proxy afbreken, dus dit legt de naam vast.
        assert "--api-route=^/api/" in args
        # Statische bestanden krijgen een 401 in plaats van een eigen OAuth-flow. De
        # backslash moet enkel blijven: YAML mag hem niet verdubbelen of opeten.
        asset_route = next(a for a in args if a.startswith("--api-route=\\."))
        assert asset_route == "--api-route=\\.(css|js|mjs|map|json|png|jpe?g|gif|svg|webp|avif|ico|woff2?|ttf|otf|eot)$"
        # Sidecar should have volumeMount for custom templates
        assert sidecar["volumeMounts"][0]["name"] == "oauth2-signin-templates"
        assert sidecar["volumeMounts"][0]["mountPath"] == "/etc/oauth2-proxy/templates"
        # Pod should have the ConfigMap volume
        volumes = doc["spec"]["template"]["spec"]["volumes"]
        oauth2_vol = [v for v in volumes if v["name"] == "oauth2-signin-templates"]
        assert len(oauth2_vol) == 1
        assert oauth2_vol[0]["configMap"]["name"] == "web-oauth2-signin"

    def test_deployment_template_with_authorization_wall_banner(self):
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "web",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 8080,
                "imageURL": "registry.example.com/static-site:latest",
                "imagePullPolicy": "Always",
                "cluster": "local",
                "hostname": "app.example.com",
                "sidecars": ["authorization-wall"],
                "sidecar_resources": declared_sidecar_resources("authorization-wall"),
                "authorization_wall": {
                    "issuer_url": "https://keycloak.example.com/realms/test",
                    "client_id": "my-client",
                    "keycloak_secret_name": "web-keycloak",
                    "cookie_secret_name": "web-oauth2-cookie",
                    "banner": "Welcome to our application. Please log in.",
                },
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        containers = doc["spec"]["template"]["spec"]["containers"]
        sidecar = containers[1]
        args = sidecar["args"]
        # Een gezette banner moet ook zichtbaar zijn, en dat kan alleen op de inlogkaart.
        assert "--skip-provider-button=false" in args
        assert "--banner=Welcome to our application. Please log in." in args

    def test_authorization_wall_configmap_section(self):
        """The sidecar template's configmap section should produce a valid ConfigMap with sign_in.html."""
        result = render_template(
            "sidecar-authorization-wall.yaml.jinja",
            {
                "section": "configmap",
                "name": "web",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        assert doc["kind"] == "ConfigMap"
        assert doc["metadata"]["name"] == "web-oauth2-signin"
        assert doc["metadata"]["namespace"] == "rig-proj"
        assert "sign_in.html" in doc["data"]
        html = doc["data"]["sign_in.html"]
        assert "Deze website heeft beperkte toegang" in html
        assert "Inloggen" in html
        assert ".ProxyPrefix" in html

    def test_deployment_template_without_sidecars(self):
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "api",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 3000,
                "imageURL": "registry.example.com/app:latest",
                "imagePullPolicy": "Always",
                "cluster": "local",
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        containers = doc["spec"]["template"]["spec"]["containers"]
        assert len(containers) == 1
        assert containers[0]["name"] == "app"

    def test_deployment_template_object_name_overrides_metadata_name(self):
        """``object_name`` renames the Deployment while ``name`` still drives the app label.

        This is how the sleep-mode waker lands a ``<name>-waker`` Deployment behind the
        same Service: the metadata name is unique, but ``app: <name>`` matches the Service.
        """
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "api",
                "object_name": "api-waker",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 8080,
                "imageURL": "registry.example.com/waker:latest",
                "imagePullPolicy": "Always",
                "cluster": "local",
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        assert doc["metadata"]["name"] == "api-waker"
        # The app label and both selectors still use ``name`` so the waker sits behind the Service.
        assert doc["metadata"]["labels"]["app"] == "api"
        assert doc["spec"]["selector"]["matchLabels"]["app"] == "api"
        assert doc["spec"]["template"]["metadata"]["labels"]["app"] == "api"

    def test_deployment_template_extra_selector_labels_in_selector_and_pod(self):
        """``extra_selector_labels`` appear in both the selector and the pod labels."""
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "api",
                "object_name": "api-waker",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 8080,
                "imageURL": "registry.example.com/waker:latest",
                "imagePullPolicy": "Always",
                "cluster": "local",
                "extra_selector_labels": {"zad-role": "waker"},
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        assert doc["spec"]["selector"]["matchLabels"]["zad-role"] == "waker"
        assert doc["spec"]["template"]["metadata"]["labels"]["zad-role"] == "waker"

    def test_deployment_template_readiness_failure_threshold_override(self):
        """``probe_readiness_failure_threshold`` overrides the default 3."""
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "api",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 8080,
                "imageURL": "registry.example.com/waker:latest",
                "imagePullPolicy": "Always",
                "cluster": "local",
                "probe_scheme": "http",
                "probe_readiness_failure_threshold": 1,
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        probe = doc["spec"]["template"]["spec"]["containers"][0]["readinessProbe"]
        assert probe["failureThreshold"] == 1

    def test_deployment_template_env_from_configmaps(self):
        """``env_from_configmaps`` add configMapRef entries to envFrom alongside secrets."""
        result = render_template(
            "deployment.yaml.jinja",
            {
                "name": "api",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "generated_at": "2024-01-01T00:00:00Z",
                "application_port": 8080,
                "imageURL": "registry.example.com/waker:latest",
                "imagePullPolicy": "Always",
                "cluster": "local",
                "env_from_secrets": ["api-waker-token"],
                "env_from_configmaps": ["api-waker-config"],
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        env_from = doc["spec"]["template"]["spec"]["containers"][0]["envFrom"]
        assert {"secretRef": {"name": "api-waker-token"}} in env_from
        assert {"configMapRef": {"name": "api-waker-config"}} in env_from

    def test_configmap_template_renders_data(self):
        """The generic configmap template emits labels and every data key."""
        result = render_template(
            "configmap.yaml.jinja",
            {
                "name": "api-waker-config",
                "namespace": "rig-proj",
                "app_label": "api",
                "project": {"name": "myproj"},
                "data": {"ZAD_APP_TITLE": "My App", "ZAD_POLL_INTERVAL_SEC": "3"},
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        assert doc["kind"] == "ConfigMap"
        assert doc["metadata"]["name"] == "api-waker-config"
        assert doc["metadata"]["labels"]["app"] == "api"
        assert doc["metadata"]["labels"]["project"] == "myproj"
        assert doc["data"]["ZAD_APP_TITLE"] == "My App"
        assert doc["data"]["ZAD_POLL_INTERVAL_SEC"] == "3"

    def test_configmap_template_app_label_defaults_to_name(self):
        """Without ``app_label`` the configmap labels fall back to ``name``."""
        result = render_template(
            "configmap.yaml.jinja",
            {
                "name": "cfg",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "data": {},
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        assert doc["metadata"]["labels"]["app"] == "cfg"

    def test_service_template_with_authorization_wall_port(self):
        result = render_template(
            "service.yaml.jinja",
            {
                "name": "web",
                "namespace": "rig-proj",
                "project": {"name": "myproj"},
                "application_port": 8080,
                "service_port": 4180,
                "inbound_ports": [8080, 9090],
            },
        )
        yaml = YAML()
        doc = yaml.load(result)
        ports = doc["spec"]["ports"]
        # The auth wall fronts the primary port (4180 -> sidecar); extra inbound ports stay direct.
        assert ports[0]["port"] == 4180
        assert ports[0]["targetPort"] == 4180
        assert [(p["port"], p["name"]) for p in ports if p["name"] != "http"] == [(9090, "p9090")]


class TestCollectManifestFiles:
    """File categorization: .sops.yaml and .to-sops.yaml go to sops list, rest to regular."""

    def test_categorizes_sops_variants(self, generator, tmp_path):
        (tmp_path / "deploy.yaml").write_text("kind: Deployment")
        (tmp_path / "secret.sops.yaml").write_text("kind: Secret")
        (tmp_path / "config.to-sops.yaml").write_text("kind: Secret")
        (tmp_path / "notes.yml").write_text("kind: ConfigMap")

        sops, regular = generator.collect_manifest_files(str(tmp_path))
        sops_names = set(sops)
        regular_names = set(regular)

        assert "secret.sops.yaml" in sops_names
        assert "config.to-sops.yaml" in sops_names
        assert "deploy.yaml" in regular_names
        assert "notes.yml" in regular_names
        assert len(sops) == 2
        assert len(regular) == 2

    def test_order_does_not_follow_the_directory(self, generator, tmp_path, monkeypatch):
        for name in ("a.yaml", "b.yaml", "c.yaml", "a.sops.yaml", "b.sops.yaml"):
            (tmp_path / name).write_text("kind: ConfigMap")
        real_glob = glob.glob
        monkeypatch.setattr(glob, "glob", lambda pattern, **kw: sorted(real_glob(pattern, **kw), reverse=True))

        sops, regular = generator.collect_manifest_files(str(tmp_path))

        assert sops == ["a.sops.yaml", "b.sops.yaml"]
        assert regular == ["a.yaml", "b.yaml", "c.yaml"]

    def test_subfolder_recursion(self, generator, tmp_path):
        sub = tmp_path / "subdir"
        sub.mkdir()
        (tmp_path / "root.yaml").write_text("a: 1")
        (sub / "nested.yaml").write_text("b: 2")

        _, shallow = generator.collect_manifest_files(str(tmp_path), include_subfolders=False)
        assert len(shallow) == 1

        _, deep = generator.collect_manifest_files(str(tmp_path), include_subfolders=True)
        assert len(deep) == 2

    def test_project_name_stripped_from_paths(self, generator, tmp_path):
        proj = tmp_path / "myproject"
        deploy = proj / "deploy-a"
        deploy.mkdir(parents=True)
        (deploy / "manifest.yaml").write_text("a: 1")

        _, regular = generator.collect_manifest_files(str(tmp_path), include_subfolders=True, project_name="myproject")
        # Path should be "deploy-a/manifest.yaml", not "myproject/deploy-a/manifest.yaml"
        assert len(regular) == 1
        assert not regular[0].startswith("myproject")
        assert regular[0] == "deploy-a/manifest.yaml"


class TestDetermineNamespaceWithPrefix:
    """Namespace prefix logic: add cluster prefix if not already present, handle unknown clusters."""

    def test_none_returns_none(self, generator):
        assert generator._determine_namespace_with_prefix(None) is None

    def test_no_deployment_returns_namespace_as_is(self, generator):
        assert generator._determine_namespace_with_prefix("my-ns") == "my-ns"

    @patch("opi.generation.manifests.get_namespace_prefix", return_value="rig-")
    def test_adds_prefix(self, mock_prefix, generator):
        result = generator._determine_namespace_with_prefix("proj", deployment={"cluster": "local"})
        assert result == "rig-proj"
        mock_prefix.assert_called_once_with("local")

    @patch("opi.generation.manifests.get_namespace_prefix", return_value="rig-")
    def test_does_not_double_prefix(self, mock_prefix, generator):
        result = generator._determine_namespace_with_prefix("rig-proj", deployment={"cluster": "local"})
        assert result == "rig-proj"
        mock_prefix.assert_called_once_with("local")

    @patch("opi.generation.manifests.get_namespace_prefix", side_effect=ValueError("unknown"))
    def test_unknown_cluster_falls_back_to_raw_namespace(self, mock_prefix, generator):
        result = generator._determine_namespace_with_prefix("proj", deployment={"cluster": "unknown"})
        assert result == "proj"
        mock_prefix.assert_called_once_with("unknown")

    def test_missing_cluster_key_does_not_crash(self, generator):
        """deployment dict without 'cluster' key should not raise KeyError."""
        result = generator._determine_namespace_with_prefix("proj", deployment={"env": "staging"})
        assert result == "proj"


class TestCreateKustomizationFiles:
    """Verify the assembled kustomization.yaml and decrypt-sops.yaml have correct content."""

    def test_kustomization_contains_resources_and_namespace(self, generator, yaml_loader, tmp_path):
        output_dir = str(tmp_path / "output")
        os.makedirs(output_dir)

        with patch("opi.generation.manifests.settings") as mock:
            mock.MANIFESTS_PATH = MANIFESTS_DIR
            generator.create_kustomization_files(
                output_dir=output_dir,
                namespace="my-ns",
                sops_files=[],
                regular_files=["deploy.yaml", "service.yaml"],
            )

        kust_path = os.path.join(output_dir, "kustomization.yaml")
        with open(kust_path) as f:
            doc = yaml_loader.load(f)

        assert doc["namespace"] == "my-ns"
        assert doc["resources"] == ["deploy.yaml", "service.yaml"]
        # No sops → no generators key
        assert "generators" not in doc or doc.get("generators") is None

    def test_sops_decrypt_files_preserve_order(self, generator, yaml_loader, tmp_path):
        """SOPS decrypt file list must preserve insertion order - nondeterministic order causes ArgoCD churn."""
        output_dir = str(tmp_path / "output")
        os.makedirs(output_dir)

        # Use enough files that set() would likely reorder them
        sops_files = [f"secret-{c}.to-sops.yaml" for c in "zyxwvutsrq"]

        with patch("opi.generation.manifests.settings") as mock:
            mock.MANIFESTS_PATH = MANIFESTS_DIR
            generator.create_kustomization_files(
                output_dir=output_dir,
                sops_files=sops_files,
                regular_files=[],
            )

        decrypt_path = os.path.join(output_dir, "decrypt-sops.yaml")
        with open(decrypt_path) as f:
            decrypt = yaml_loader.load(f)

        expected = [f"secret-{c}.sops.yaml" for c in "zyxwvutsrq"]
        assert decrypt["files"] == expected, "SOPS file order must be preserved (not randomized by set())"

    def test_sops_creates_decrypt_file_with_converted_filenames(self, generator, yaml_loader, tmp_path):
        output_dir = str(tmp_path / "output")
        os.makedirs(output_dir)

        with patch("opi.generation.manifests.settings") as mock:
            mock.MANIFESTS_PATH = MANIFESTS_DIR
            generator.create_kustomization_files(
                output_dir=output_dir,
                sops_files=["secret.to-sops.yaml", "creds.sops.yaml"],
                regular_files=["deploy.yaml"],
            )

        # kustomization should reference decrypt-sops.yaml as generator
        kust_path = os.path.join(output_dir, "kustomization.yaml")
        with open(kust_path) as f:
            kust = yaml_loader.load(f)
        assert kust["generators"] == ["decrypt-sops.yaml"]

        # decrypt-sops.yaml should convert .to-sops.yaml → .sops.yaml
        decrypt_path = os.path.join(output_dir, "decrypt-sops.yaml")
        with open(decrypt_path) as f:
            decrypt = yaml_loader.load(f)
        files = set(decrypt["files"])
        assert "secret.sops.yaml" in files  # converted from .to-sops.yaml
        assert "creds.sops.yaml" in files  # kept as-is

    def test_sops_both_halves_of_one_pair_are_listed_once(self, generator, yaml_loader, tmp_path):
        output_dir = str(tmp_path / "output")
        os.makedirs(output_dir)

        with patch("opi.generation.manifests.settings") as mock:
            mock.MANIFESTS_PATH = MANIFESTS_DIR
            generator.create_kustomization_files(
                output_dir=output_dir,
                sops_files=["a.to-sops.yaml", "a.sops.yaml", "b.to-sops.yaml"],
                regular_files=[],
            )

        decrypt_path = os.path.join(output_dir, "decrypt-sops.yaml")
        with open(decrypt_path) as f:
            decrypt = yaml_loader.load(f)

        assert decrypt["files"] == ["a.sops.yaml", "b.sops.yaml"]

    def test_excludes_meta_files_from_resources(self, generator, yaml_loader, tmp_path):
        output_dir = str(tmp_path / "output")
        os.makedirs(output_dir)

        with patch("opi.generation.manifests.settings") as mock:
            mock.MANIFESTS_PATH = MANIFESTS_DIR
            generator.create_kustomization_files(
                output_dir=output_dir,
                sops_files=[],
                regular_files=["deploy.yaml", "kustomization.yaml", "decrypt-sops.yaml"],
            )

        kust_path = os.path.join(output_dir, "kustomization.yaml")
        with open(kust_path) as f:
            doc = yaml_loader.load(f)
        assert doc["resources"] == ["deploy.yaml"]

    def test_helm_charts_added_to_kustomization(self, generator, yaml_loader, tmp_path):
        output_dir = str(tmp_path / "output")
        os.makedirs(output_dir)

        charts = [{"name": "nginx", "version": "1.0.0", "repo": "https://charts.example.com"}]

        with patch("opi.generation.manifests.settings") as mock:
            mock.MANIFESTS_PATH = MANIFESTS_DIR
            generator.create_kustomization_files(
                output_dir=output_dir,
                sops_files=[],
                regular_files=[],
                helm_charts=charts,
            )

        kust_path = os.path.join(output_dir, "kustomization.yaml")
        with open(kust_path) as f:
            doc = yaml_loader.load(f)
        assert doc["helmCharts"] == charts

    @patch("opi.generation.manifests.get_namespace_prefix", return_value="rig-")
    def test_namespace_gets_cluster_prefix(self, mock_prefix, generator, yaml_loader, tmp_path):
        output_dir = str(tmp_path / "output")
        os.makedirs(output_dir)

        with patch("opi.generation.manifests.settings") as mock:
            mock.MANIFESTS_PATH = MANIFESTS_DIR
            generator.create_kustomization_files(
                output_dir=output_dir,
                namespace="proj",
                sops_files=[],
                regular_files=[],
                deployment={"cluster": "local"},
            )

        kust_path = os.path.join(output_dir, "kustomization.yaml")
        with open(kust_path) as f:
            doc = yaml_loader.load(f)
        assert doc["namespace"] == "rig-proj"


class TestCreateManifestFileEndToEnd:
    """End-to-end: template → file on disk with correct content."""

    def test_creates_file_with_rendered_content(self, generator, tmp_path):
        template = tmp_path / "template.yaml.jinja"
        template.write_text("apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: {{ name }}")
        output_dir = str(tmp_path / "output")

        path = generator.create_manifest_file(
            template_path=str(template),
            values={"name": "my-config"},
            output_dir=output_dir,
            output_filename="configmap",
        )

        yaml = YAML()
        with open(path) as f:
            doc = yaml.load(f)
        assert doc["metadata"]["name"] == "my-config"
        assert path.endswith("configmap.yaml")

    def test_sops_flag_changes_extension(self, generator, tmp_path):
        template = tmp_path / "t.yaml.jinja"
        template.write_text("data: x")

        path = generator.create_manifest_file(
            template_path=str(template),
            values={},
            output_dir=str(tmp_path / "out"),
            output_filename="secret",
            use_sops=True,
        )
        assert path.endswith("secret.to-sops.yaml")

    def test_missing_template_raises(self, generator, tmp_path):
        with pytest.raises(RuntimeError, match="Failed to create manifest"):
            generator.create_manifest_file(
                template_path="/nonexistent",
                values={},
                output_dir=str(tmp_path),
                output_filename="out",
            )


class TestCreateMultipleManifests:
    """Partial failure handling: one bad config should not block the others."""

    def test_continues_past_failures(self, generator, tmp_path):
        good = tmp_path / "good.yaml.jinja"
        good.write_text("ok: true")
        output_dir = str(tmp_path / "output")

        configs = [
            {"template_path": "/nonexistent", "values": {}, "output_filename": "bad"},
            {"template_path": str(good), "values": {}, "output_filename": "good"},
        ]

        results = generator.create_multiple_manifests(configs, output_dir)
        assert len(results) == 1
        assert results[0].endswith("good.yaml")
