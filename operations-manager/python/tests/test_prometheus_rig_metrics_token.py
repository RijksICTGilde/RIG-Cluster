"""Elke rig-metrics-scrape-job draagt het scrape-token, in elke Prometheus-overlay (RC-320).

Het Keycloak-endpoint ``/realms/master/rig-metrics`` weigert zonder Bearer-token (401).
De grendel rendert elke overlay, zodat ook een gekopieerde overlay niet zonder token uitgaat.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from opi.core.cluster_config import get_cluster_config

_REPO_ROOT = Path(__file__).resolve().parents[3]
_OVERLAYS = _REPO_ROOT / "infrastructure/bootstrap/infrastructure/prometheus/controller/overlays"

#: Het blok zoals kubernetes-pods het ook draagt: het token uit het secret
#: prometheus-metrics-auth, gemount onder /etc/prometheus/secrets/metrics-auth.
_TOKEN_BLOK = {
    "type": "Bearer",
    "credentials_file": "/etc/prometheus/secrets/metrics-auth/token",
}

#: The rendered pod template of a project deployment with the metrics-scraper service.
_METRICS_SCRAPER_GOLDEN = "operations-manager/python/tests/golden/manifests/deployment-metrics-scraper.golden.yaml"

#: Endpoints die zonder het scrape-token geen inhoud geven.
_TOKEN_AFGESCHERMD = {"/realms/master/rig-metrics"}


def _scrape_configs(overlay: Path) -> list[dict]:
    rendered = subprocess.run(
        ["kustomize", "build", str(overlay), "--load-restrictor", "LoadRestrictionsNone"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    configmap = next(
        document
        for document in yaml.safe_load_all(rendered)
        if document and document["kind"] == "ConfigMap" and document["metadata"]["name"] == "prometheus-config"
    )
    return yaml.safe_load(configmap["data"]["prometheus.yml"])["scrape_configs"]


@pytest.fixture(scope="module")
def jobs_per_overlay() -> dict[str, list[dict]]:
    """De scrape-jobs per overlay, op de gerenderde configmap: een patch die de hele
    configmap vervangt (zoals odcn-staging) toetst je niet door het patchbestand te lezen."""
    if shutil.which("kustomize") is None:
        pytest.skip("kustomize ontbreekt")
    return {
        overlay.name: _scrape_configs(overlay)
        for overlay in sorted(_OVERLAYS.iterdir())
        if (overlay / "kustomization.yaml").exists()
    }


def test_elke_rig_metrics_job_draagt_het_scrape_token(jobs_per_overlay: dict[str, list[dict]]) -> None:
    for overlay, jobs in jobs_per_overlay.items():
        for job in jobs:
            if job.get("metrics_path") in _TOKEN_AFGESCHERMD:
                assert job.get("authorization") == _TOKEN_BLOK, (
                    f"{overlay}: job {job['job_name']} scrapet {job['metrics_path']} zonder het scrape-token"
                )


def test_minstens_een_rig_metrics_job_is_gevonden(jobs_per_overlay: dict[str, list[dict]]) -> None:
    """Zonder deze vloer wordt de grendel hierboven groen op de dag dat niets het endpoint
    meer scrapet, of op een render die geen enkele overlay oplevert."""
    gevonden = [
        f"{overlay}/{job['job_name']}"
        for overlay, jobs in jobs_per_overlay.items()
        for job in jobs
        if job.get("metrics_path") in _TOKEN_AFGESCHERMD
    ]
    assert gevonden, f"geen enkele overlay scrapet {_TOKEN_AFGESCHERMD}: grendel meet niets"


#: The cluster in opi.core.cluster_config per overlay directory; an overlay missing here
#: fails the guards, so a new overlay cannot ride along without the filter.
OVERLAY_CLUSTERS = {
    "sandboxed-local": "sandboxed-local",
    "odcn": "odcn-production",
    "odcn-staging": "odcn-staging",
}

#: Relabel actions that cannot drop a target. An action that is neither listed here nor
#: keep or drop fails the evaluator instead of being ignored.
_NEUTRAL_ACTIONS = {"replace", "labelmap"}

#: The trees holding the pod templates with prometheus.io/scrape.
_ANNOTATED_TREES = ("infrastructure", "bootstrap")


def _regex_text(regex: object) -> str:
    """YAML reads ``regex: true`` as a bool; Prometheus reads the same field as a string."""
    if isinstance(regex, bool):
        return "true" if regex else "false"
    return str(regex)


def _is_kept(relabel_configs: list[dict], meta_labels: dict[str, str]) -> bool:
    """Whether a target with these meta labels survives the keep and drop rules.

    Prometheus anchors the regex, hence ``re.fullmatch``.
    """
    for rule in relabel_configs:
        action = rule.get("action", "replace")
        if action in _NEUTRAL_ACTIONS:
            continue
        assert action in {"keep", "drop"}, f"unknown relabel action {action!r}: the evaluator does not measure it"
        separator = rule.get("separator", ";")
        value = separator.join(meta_labels.get(label, "") for label in rule["source_labels"])
        matched = re.fullmatch(_regex_text(rule["regex"]), value) is not None
        if (action == "keep") != matched:
            return False
    return True


def _pod_job(jobs: list[dict]) -> dict:
    return next(job for job in jobs if job["job_name"] == "kubernetes-pods")


def _meta(namespace: str, labels: dict[str, str]) -> dict[str, str]:
    """The meta labels of a pod target: namespace, pod labels and the scrape annotation."""
    return {
        "__meta_kubernetes_namespace": namespace,
        "__meta_kubernetes_pod_annotation_prometheus_io_scrape": "true",
        **{f"__meta_kubernetes_pod_label_{key.replace('-', '_')}": value for key, value in labels.items()},
    }


def _annotated_pod_templates() -> list[tuple[Path, dict[str, str]]]:
    """Every pod template in the repo with ``prometheus.io/scrape: "true"``, with its pod labels.

    Finds both a plain ``metadata`` block and the ``inheritedMetadata`` of a CNPG cluster.
    """
    found: list[tuple[Path, dict[str, str]]] = []

    def walk(path: Path, node: object) -> None:
        if isinstance(node, dict):
            annotations = node.get("annotations")
            if isinstance(annotations, dict) and annotations.get("prometheus.io/scrape") == "true":
                found.append((path, node.get("labels") or {}))
            for value in node.values():
                walk(path, value)
        elif isinstance(node, list):
            for value in node:
                walk(path, value)

    for tree in _ANNOTATED_TREES:
        for path in sorted((_REPO_ROOT / tree).rglob("*.yaml")):
            try:
                documents = list(yaml.safe_load_all(path.read_text()))
            except yaml.YAMLError, UnicodeDecodeError:
                continue
            for document in documents:
                walk(path, document)
    return found


def test_kubernetes_pods_keeps_only_zad_pods(jobs_per_overlay: dict[str, list[dict]]) -> None:
    for overlay, jobs in jobs_per_overlay.items():
        assert overlay in OVERLAY_CLUSTERS, f"overlay {overlay} is missing from OVERLAY_CLUSTERS"
        cluster = get_cluster_config(OVERLAY_CLUSTERS[overlay])
        operations_namespace = cluster["namespace"]
        prefix = cluster["namespace_prefix"]
        relabel_configs = _pod_job(jobs)["relabel_configs"]

        kept = [
            (operations_namespace, {}),
            (f"{prefix}demo", {"component": "application"}),
        ]
        dropped = [
            (f"{prefix}demo", {}),
            ("tnt-foo", {"component": "application"}),
            ("kube-system", {"component": "application"}),
            ("istio-system", {}),
            ("rig-gateway", {}),
        ]
        for namespace, labels in kept:
            assert _is_kept(relabel_configs, _meta(namespace, labels)), (
                f"{overlay}: the pod in {namespace} with {labels} is dropped although ZAD deployed it"
            )
        for namespace, labels in dropped:
            assert not _is_kept(relabel_configs, _meta(namespace, labels)), (
                f"{overlay}: the pod in {namespace} with {labels} gets the scrape token although ZAD did not deploy it"
            )


def test_every_token_job_is_scoped_to_zad(jobs_per_overlay: dict[str, list[dict]]) -> None:
    """No job carrying the scrape token reaches a pod outside ZAD."""
    for overlay, jobs in jobs_per_overlay.items():
        operations_namespace = get_cluster_config(OVERLAY_CLUSTERS[overlay])["namespace"]
        for job in jobs:
            if job.get("authorization") != _TOKEN_BLOK:
                continue
            if job["job_name"] == "kubernetes-pods":
                assert not _is_kept(job["relabel_configs"], _meta("tnt-foo", {"component": "application"})), (
                    f"{overlay}: kubernetes-pods sends the token to a pod outside ZAD"
                )
                continue
            for discovery in job.get("kubernetes_sd_configs", []):
                assert discovery.get("namespaces", {}).get("own_namespace") is True, (
                    f"{overlay}: job {job['job_name']} carries the token and discovers outside its own namespace"
                )
            for static in job.get("static_configs", []):
                for target in static["targets"]:
                    assert target.split(":")[0].endswith(f".{operations_namespace}"), (
                        f"{overlay}: job {job['job_name']} carries the token to {target}"
                    )


def test_platform_pod_jobs_use_own_namespace(jobs_per_overlay: dict[str, list[dict]]) -> None:
    for overlay, jobs in jobs_per_overlay.items():
        for job in jobs:
            if job["job_name"] == "kubernetes-pods":
                continue
            for discovery in job.get("kubernetes_sd_configs", []):
                if discovery.get("role") != "pod":
                    continue
                assert discovery.get("namespaces", {}).get("own_namespace") is True, (
                    f"{overlay}: job {job['job_name']} discovers pods outside its own namespace"
                )


def test_every_scrape_annotated_zad_pod_is_kept(jobs_per_overlay: dict[str, list[dict]]) -> None:
    """Every ZAD pod template with the scrape annotation stays a target, in every overlay."""
    templates = _annotated_pod_templates()
    assert len(templates) >= 4, f"fewer than four annotated pod templates found: {templates}"

    for overlay, jobs in jobs_per_overlay.items():
        cluster = get_cluster_config(OVERLAY_CLUSTERS[overlay])
        relabel_configs = _pod_job(jobs)["relabel_configs"]
        for path, labels in templates:
            assert _is_kept(relabel_configs, _meta(cluster["namespace"], labels)), (
                f"{overlay}: the pod template in {path.relative_to(_REPO_ROOT)} is no longer scraped"
            )

        project_pod = yaml.safe_load((_REPO_ROOT / _METRICS_SCRAPER_GOLDEN).read_text())["spec"]["template"]["metadata"]
        assert _is_kept(relabel_configs, _meta(f"{cluster['namespace_prefix']}myproject", project_pod["labels"])), (
            f"{overlay}: a project pod with metrics-scraper is no longer scraped"
        )
