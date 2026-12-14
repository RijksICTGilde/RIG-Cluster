"""Golden-manifest byte-diff harness (RC-5 Phase 0 guardrail).

Purpose
-------
The RC-5 migration ("Uniform, Declarative Platform Services") progressively moves
the per-service manifest contribution -- the ``component_uses_*`` flags and the
``env_from_secrets`` / ``sidecars`` / ``storage_configs`` / ``metrics_config`` /
``attachment_secret_mounts`` variables assembled in
``ProjectManager.create_application_manifests`` -- onto per-service providers
(``contribute_manifest_context``). The plan flags that manifest cutover (Phase 6)
as the highest regression risk and mandates a byte-diff guardrail established
*before* any behaviour changes.

This module is that guardrail. For a representative matrix of service scenarios it
renders the affected Jinja templates through the real, connector-free renderer
(``opi.generation.manifests.render_template``) and byte-compares the output against
committed golden files under ``tests/golden/manifests/``. Rendering happens at the
template layer (Layer A) because it is fully deterministic offline; the full
``process_project`` pipeline (Layer B) needs live git/SOPS/keycloak/db/minio and
non-deterministic SOPS encryption, which cannot be byte-compared.

The single non-deterministic template field, ``generated_at`` (normally
``datetime.now(UTC)``), is pinned to a fixed value here.

What each phase does with this harness
--------------------------------------
* Phases 1-5 do not touch the manifest templates or the assembled context, so the
  golden files must stay byte-identical -- a diff means an unintended regression.
* Phase 6 extracts the context assembly into ``contribute_manifest_context``. The
  providers must emit the *same* context keys, so these golden renders must remain
  byte-identical. A dedicated Phase 6 test additionally asserts the provider-emitted
  context dict equals the expected dict per service.

Regenerating goldens
--------------------
Intentional template changes require regenerating the goldens::

    UPDATE_GOLDEN=1 uv run pytest tests/test_golden_manifests.py -q

Review the resulting diff carefully -- an unexpected change here is exactly the
class of regression this harness exists to catch. Never regenerate blindly.
"""

import os
from pathlib import Path

import pytest
from opi.generation.manifests import render_template
from opi.services.sidecars import declared_sidecar_resources
from tests.platform_image_fixtures import TEST_IMAGES
from tests.test_template_injection_sweep import BACKUP_CTX

GOLDEN_DIR = Path(__file__).parent / "golden" / "manifests"

# Fixed timestamp so renders are byte-stable (real code uses datetime.now(UTC)).
FIXED_GENERATED_AT = "2024-01-01T00:00:00Z"


def _deployment_vars(**overrides: object) -> dict[str, object]:
    """Realistic per-component deployment variables.

    Mirrors the ``variables`` dict built in
    ``ProjectManager.create_application_manifests`` (project_manager.py:5111-5167)
    so the golden output reflects what the real pipeline renders. Scenarios override
    only the service-contribution keys they exercise.
    """
    base: dict[str, object] = {
        "name": "prod-web",
        "deployment_name": "prod",
        "component_name": "web",
        "namespace": "rig-myproject",
        "hostname": "web.example.com",
        "project": {"name": "myproject"},
        "cluster": "odcn-production",
        "pod_replacement_mode": "RollingUpdate",
        "imageURL": "ghcr.io/org/web:1.2.3",
        "imagePullPolicy": "IfNotPresent",
        # De eigen serviceaccount van het project (RC-177), zoals de echte variables-dict
        # hem ook zet.
        "service_account_name": "myproject-sa",
        "application_port": 8080,
        "service_port": 8080,
        "inbound_ports": [8080],
        # Base probe mirrors project_manager: tcp scheme, probe_port None (falls back to
        # application_port). The health-check service overrides these; the template keeps
        # its own path defaults (| default('/')), so no probe_*_path key in the base.
        "probe_scheme": "tcp",
        "probe_port": None,
        "path": "/",
        # Per sidecar the resources it renders with; the real variables dict carries the
        # declaration of each service with the tuner's override on top.
        "sidecar_resources": declared_sidecar_resources("authorization-wall")
        | declared_sidecar_resources("web-application-firewall"),
        "storage_configs": [],
        "env_vars": {},
        # Platform secret is always present and last of the "always" secrets.
        "env_from_secrets": ["prod-web-platform"],
        "attachment_secret_mounts": [],
        "enable_tls": True,
        "ip_whitelist": None,
        "imagePullSecretsMap": {},
        "generated_at": FIXED_GENERATED_AT,
        "ca_config": {"enabled": False},
        "metrics_config": None,
        "resources_requests_memory": "128Mi",
        "resources_requests_cpu": "100m",
        "resources_limits_memory": "256Mi",
        "resources_limits_cpu": "500m",
        "replicas": 1,
        "security": None,
        "command": None,
    }
    base.update(overrides)
    return base


# Deployment env_from_secrets orderings mirror project_manager.py:5061-5098:
# deployment-level service secrets first (db, minio, keycloak, redis, metrics),
# then the always-present platform secret, then the optional per-component user secret.
_AUTH_WALL = {
    "issuer_url": "https://keycloak.example.com/realms/myproject-odcn-production",
    "client_id": "prod-web",
    "keycloak_secret_name": "prod-keycloak",
    "cookie_secret_name": "prod-web-oauth2-cookie",
    "banner": None,
}

# The namespace of default-deny-network-policy below, so the posture gate sees the run
# pods as isolated, and the production cluster type like the deployment scenarios.
_RUN_POD_CTX: dict[str, object] = {
    **BACKUP_CTX,
    "namespace": "rig-myproject",
    "cluster": "odcn-production",
    "service_account_name": "myproject-sa",
}
_BACKUP_IMAGE = TEST_IMAGES["rig-backup"]

# Each scenario: (id, template_name, variables). The id is the golden filename stem.
SCENARIOS: list[tuple[str, str, dict[str, object]]] = [
    # --- deployment.yaml.jinja: one per service contribution ------------------
    ("deployment-web-only", "deployment.yaml.jinja", _deployment_vars()),
    (
        "deployment-postgresql",
        "deployment.yaml.jinja",
        _deployment_vars(env_from_secrets=["prod-database", "prod-web-platform"]),
    ),
    (
        "deployment-minio",
        "deployment.yaml.jinja",
        _deployment_vars(env_from_secrets=["prod-minio", "prod-web-platform"]),
    ),
    (
        "deployment-keycloak",
        "deployment.yaml.jinja",
        _deployment_vars(env_from_secrets=["prod-keycloak", "prod-web-platform"]),
    ),
    (
        "deployment-redis",
        "deployment.yaml.jinja",
        _deployment_vars(env_from_secrets=["prod-redis", "prod-web-platform"]),
    ),
    (
        "deployment-metrics-scraper",
        "deployment.yaml.jinja",
        _deployment_vars(
            env_from_secrets=["prod-metrics-auth", "prod-web-platform"],
            metrics_config={"port": 9090, "path": "/metrics"},
        ),
    ),
    (
        # Explicit port AND path, both differing from the fallbacks (application_port /
        # "/metrics"), so the prometheus.io annotations must render the configured
        # values. Locks the metrics-scraper latent-fix: the service now propagates the
        # real port/path (metrics_scraper.contribute_manifest_context) instead of the
        # template always falling back to the app port / "/metrics".
        "deployment-metrics-scraper-explicit",
        "deployment.yaml.jinja",
        _deployment_vars(
            env_from_secrets=["prod-metrics-auth", "prod-web-platform"],
            metrics_config={"port": 9464, "path": "/actuator/prometheus"},
        ),
    ),
    (
        # health-check service: an http probe on a separate monitoring port (8081, not
        # the mTLS application_port 8080) with distinct liveness/readiness paths. This is
        # what health_check.contribute_manifest_context puts in template_vars. Locks that
        # the six probe port lines target probe_port, and paths + scheme render.
        "deployment-health-check-http",
        "deployment.yaml.jinja",
        _deployment_vars(
            probe_scheme="http",
            probe_port=8081,
            probe_liveness_path="/health/live",
            probe_readiness_path="/health/ready",
        ),
    ),
    (
        "deployment-storage",
        "deployment.yaml.jinja",
        _deployment_vars(
            storage_configs=[
                {
                    "name": "data",
                    "type": "persistent",
                    "mount-path": "/data",
                    "size": "10Gi",
                    "pvc_name": "prod-web-data",
                },
                {"name": "temp", "type": "ephemeral", "mount-path": "/tmp", "size": "500Mi"},
            ],
        ),
    ),
    (
        "deployment-attachments",
        "deployment.yaml.jinja",
        _deployment_vars(
            attachment_secret_mounts=[
                {
                    "name": "cert-attachment",
                    "mount_path": "/etc/certs/tls.crt",
                    "sub_path": "tls.crt",
                    "secret_name": "prod-web-attachment-cert",
                }
            ],
        ),
    ),
    (
        "deployment-authorization-wall",
        "deployment.yaml.jinja",
        _deployment_vars(
            env_from_secrets=["prod-keycloak", "prod-web-platform"],
            service_port=4180,
            sidecars=["authorization-wall"],
            authorization_wall=_AUTH_WALL,
        ),
    ),
    (
        "deployment-full-stack",
        "deployment.yaml.jinja",
        _deployment_vars(
            env_vars={"APP_ENV": "production"},
            env_from_secrets=[
                "prod-database",
                "prod-minio",
                "prod-keycloak",
                "prod-redis",
                "prod-web-platform",
                "prod-web-user",
            ],
            storage_configs=[
                {
                    "name": "data",
                    "type": "persistent",
                    "mount-path": "/data",
                    "size": "10Gi",
                    "pvc_name": "prod-web-data",
                },
            ],
        ),
    ),
    (
        # Kind/sandbox securityContext branch (numeric UID + fsGroup for PVC write).
        "deployment-sandbox-storage",
        "deployment.yaml.jinja",
        _deployment_vars(
            cluster="sandboxed-local",
            namespace="rig-myproject",
            security={"runAsUser": 1001, "runAsGroup": 1001, "fsGroup": 1001},
            storage_configs=[
                {
                    "name": "data",
                    "type": "persistent",
                    "mount-path": "/data",
                    "size": "1Gi",
                    "pvc_name": "prod-web-data",
                },
            ],
        ),
    ),
    # --- service.yaml.jinja ----------------------------------------------------
    (
        "service-basic",
        "service.yaml.jinja",
        {
            "name": "prod-web",
            "namespace": "rig-myproject",
            "project": {"name": "myproject"},
            "application_port": 8080,
            "inbound_ports": [8080],
        },
    ),
    (
        # Auth-wall fronts the primary port on 4180; extra inbound ports stay direct.
        "service-authorization-wall",
        "service.yaml.jinja",
        {
            "name": "prod-web",
            "namespace": "rig-myproject",
            "project": {"name": "myproject"},
            "application_port": 8080,
            "service_port": 4180,
            "inbound_ports": [8080, 9090],
        },
    ),
    # --- ingress.yaml.jinja (publish-on-web) -----------------------------------
    (
        "ingress-publish-on-web",
        "ingress.yaml.jinja",
        {
            "name": "prod-web-ingress",
            "hostname": "web.example.com",
            "enable_tls": True,
            "cluster_issuer": "letsencrypt-prod",
            "tls_secret_name": "prod-web-tls",
        },
    ),
    # --- httproute/tlsroute/listenerset.yaml.jinja (gateway routing) -----------
    (
        # A hostname in the cluster zone: straight onto the shared listener of the Gateway.
        "httproute-shared-listener",
        "httproute.yaml.jinja",
        {
            "name": "prod-web",
            "hostname": "web.example.com",
            "service_name": "prod-web",
            "service_port": 8080,
            "path": "/api",
            "rewrite": "/",
            "enable_tls": True,
            "external_dns_target": "lb.example.com",
            "parent": {
                "kind": "Gateway",
                "name": "rig-gateway",
                "namespace": "rig-gateway",
                "section_name": "https",
            },
        },
    ),
    (
        # A hostname with a certificate of its own: onto a listener of the project.
        "httproute-own-listener",
        "httproute.yaml.jinja",
        {
            "name": "prod-web",
            "hostname": "app.example.nl",
            "service_name": "prod-web",
            "service_port": 8080,
            "path": "/",
            "enable_tls": True,
            "parent": {
                "kind": "ListenerSet",
                "name": "prod-listeners",
                "namespace": None,
                "section_name": "app-example-nl",
            },
        },
    ),
    (
        "tlsroute-passthrough",
        "tlsroute.yaml.jinja",
        {
            "name": "prod-web",
            "hostname": "app.example.nl",
            "service_name": "prod-web",
            "service_port": 8443,
            "parent": {
                "kind": "ListenerSet",
                "name": "prod-own-listeners",
                "namespace": None,
                "section_name": "app-example-nl",
            },
        },
    ),
    (
        # Both sets: cert-manager issues for the one, the customer brought the other.
        "listenerset-both-sets",
        "listenerset.yaml.jinja",
        {
            "namespace": "rig-myproject",
            "gateway": {"name": "rig-gateway", "namespace": "rig-gateway"},
            "listener_sets": [
                {
                    "name": "prod-listeners",
                    "issuer_name": "letsencrypt-example-nl-prod",
                    "cluster_issuer": None,
                    "listeners": [
                        {
                            "name": "app-example-nl",
                            "hostname": "app.example.nl",
                            "port": 443,
                            "tls_secret_name": "prod-web-tls",
                            "passthrough": False,
                        }
                    ],
                },
                {
                    "name": "prod-own-listeners",
                    "issuer_name": None,
                    "cluster_issuer": None,
                    "listeners": [
                        {
                            "name": "eigen-example-nl",
                            "hostname": "eigen.example.nl",
                            "port": 443,
                            "tls_secret_name": "prod-api-provided-tls",
                            "passthrough": False,
                        },
                        {
                            "name": "door-example-nl",
                            "hostname": "door.example.nl",
                            "port": 443,
                            "passthrough": True,
                        },
                    ],
                },
            ],
        },
    ),
    (
        # The Let's Encrypt Issuer with the gateway solver instead of the ingress solver.
        "issuer-letsencrypt-gateway",
        "issuer-letsencrypt.yaml.jinja",
        {
            "issuer_name": "letsencrypt-example-nl-prod",
            "issuer_secret_name": "letsencrypt-example-nl-prod-key",
            "contact_email": "rig-platform@rijksoverheid.nl",
            "staging": False,
            "namespace": "rig-myproject",
            "gateway": {
                "name": "rig-gateway",
                "namespace": "rig-gateway",
                "http_listener": {"name": "http", "port": 80},
            },
        },
    ),
    # --- pvc.yaml.jinja (persistent-storage) -----------------------------------
    (
        "pvc-persistent",
        "pvc.yaml.jinja",
        {
            "name": "prod-web-data",
            "namespace": "rig-myproject",
            "access_modes": ["ReadWriteOnce"],
            "storage_class_name": "standard",
            "size": "10Gi",
            "backup_enabled": True,
        },
    ),
    # --- sidecar-authorization-wall.yaml.jinja (configmap section) -------------
    (
        "sidecar-authorization-wall-configmap",
        "sidecar-authorization-wall.yaml.jinja",
        {
            "section": "configmap",
            "name": "prod-web",
            "namespace": "rig-myproject",
            "project": {"name": "myproject"},
        },
    ),
    (
        # high-availability at two instances: the rolling-update surge, the topology
        # spread and the replica count. One replica stays byte-identical to
        # deployment-web-only above, which is what locks that the three fields only
        # appear above one.
        "deployment-high-availability",
        "deployment.yaml.jinja",
        _deployment_vars(replicas=2),
    ),
    # --- pod-disruption-budget.yaml.jinja (deployment-wide, high-availability) -
    (
        "pod-disruption-budget",
        "pod-disruption-budget.yaml.jinja",
        {
            "name": "prod-web-pdb",
            "namespace": "rig-myproject",
            "pod_selector": {"app": "prod-web", "component": "application"},
        },
    ),
    # --- default-deny-network-policy.yaml.jinja (namespace-wide) ---------------
    # The posture gate lints this directory: without it, kube-linter sees no policy
    # for the workloads above and reports every pod as non-isolated.
    (
        "networkpolicy-default-deny",
        "default-deny-network-policy.yaml.jinja",
        {"name": "default-deny-network-policy", "namespace": "rig-myproject"},
    ),
    # --- run pods (backup, restore, job, db-console) ----------------------------
    # Not part of the deployment pipeline, but the posture gate lints this directory,
    # so every pod OPI starts in a tenant namespace belongs here too.
    *[
        (
            template.removesuffix(".yaml.jinja"),
            template,
            {**_RUN_POD_CTX, "backup_image": _BACKUP_IMAGE},
        )
        for template in (
            "backup-pod.yaml.jinja",
            "backup-database-pod.yaml.jinja",
            "backup-bucket-pod.yaml.jinja",
            "backup-bucket-mirror-pod.yaml.jinja",
            "restore-pod.yaml.jinja",
            "restore-database-pod.yaml.jinja",
            "restore-bucket-pod.yaml.jinja",
        )
    ],
    (
        "job-pod",
        "job-pod.yaml.jinja",
        {
            **_RUN_POD_CTX,
            "name": "job-myproject-prod-ab12",
            "project": {"name": "myproject"},
            "extra_labels": {"rig.zad/run": "ab12", "rig.zad/run-kind": "job"},
            "extra_annotations": {"rig.zad/job-image": "ghcr.io/org/web:1.2.3"},
            "target_deployment": "prod",
            "ttl_seconds": 3600,
            "image": "ghcr.io/org/web:1.2.3",
            "command": "alembic upgrade head",
            "db_secret_name": "prod-database",
        },
    ),
    (
        "db-console-pod",
        "db-console-pod.yaml.jinja",
        {
            **_RUN_POD_CTX,
            "name": "dbconsole-myproject-prod-abcd1234",
            "project": {"name": "myproject"},
            "extra_labels": {"rig.zad/db-console": "abcd1234"},
            "extra_annotations": {"rig.zad/expires-at": "2026-06-26T22:00:00+00:00"},
            "target_deployment": "prod",
            "ttl_seconds": 3600,
            "tool_image": f"ghcr.io/{TEST_IMAGES['pgweb']}",
            "application_port": 8081,
            "tool_args": ["--bind=0.0.0.0", "--listen=8081", "--readonly"],
            "secret_name": "dbconsole-myproject-prod-abcd1234",
            "hostname": "dbconsole-abcd1234.example.com",
            "sidecar_resources": declared_sidecar_resources("authorization-wall"),
            "authorization_wall": {
                "issuer_url": "https://keycloak.example.com/realms/operations-manager",
                "client_id": "dbconsole-abcd1234",
                "keycloak_secret_name": "dbconsole-myproject-prod-abcd1234",
                "cookie_secret_name": "dbconsole-myproject-prod-abcd1234",
                "authenticated_emails_configmap": "dbconsole-myproject-prod-abcd1234-emails",
            },
        },
    ),
]

_UPDATE = os.environ.get("UPDATE_GOLDEN") == "1"


@pytest.mark.parametrize(("scenario_id", "template_name", "variables"), SCENARIOS, ids=[s[0] for s in SCENARIOS])
def test_golden_manifest(scenario_id: str, template_name: str, variables: dict[str, object]) -> None:
    rendered = render_template(template_name, variables)
    golden_path = GOLDEN_DIR / f"{scenario_id}.golden.yaml"

    if _UPDATE:
        GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
        golden_path.write_text(rendered, encoding="utf-8")
        pytest.skip(f"UPDATE_GOLDEN: wrote {golden_path.name}")

    assert golden_path.exists(), (
        f"Missing golden file {golden_path}. Generate it with "
        f"`UPDATE_GOLDEN=1 uv run pytest tests/test_golden_manifests.py` and review the diff before committing."
    )
    expected = golden_path.read_text(encoding="utf-8")
    assert rendered == expected, (
        f"Rendered manifest for '{scenario_id}' drifted from its golden file.\n"
        f"If this change is intentional, regenerate with UPDATE_GOLDEN=1 and review the diff. "
        f"Template: {template_name}"
    )


def test_all_scenarios_have_unique_ids() -> None:
    ids = [s[0] for s in SCENARIOS]
    assert len(ids) == len(set(ids)), "Duplicate scenario ids in SCENARIOS"


def test_no_orphan_golden_files() -> None:
    """Every committed golden must map to a scenario, so stale goldens can't linger."""
    if not GOLDEN_DIR.exists():
        pytest.skip("golden dir not created yet")
    expected_names = {f"{s[0]}.golden.yaml" for s in SCENARIOS}
    actual_names = {p.name for p in GOLDEN_DIR.glob("*.golden.yaml")}
    orphans = actual_names - expected_names
    assert not orphans, f"Orphan golden files with no scenario: {sorted(orphans)}"
