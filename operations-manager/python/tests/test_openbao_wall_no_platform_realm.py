"""The wall gets its issuer from OPI, not from a literal realm name (RC-545).

The plan's hard requirement is that no manifest under the openbao infrastructure names a
realm: ``grep -rn "rig-platform" infrastructure/bootstrap/infrastructure/openbao/`` has to
stay empty. This is the automated form of that grep, plus the one env var it protects:
without it, a future edit could put a literal issuer back into ``wall-deployment.yaml``
and nothing in the test suite would notice.
"""

from __future__ import annotations

from pathlib import Path

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]
_OPENBAO_DIR = _REPO_ROOT / "infrastructure/bootstrap/infrastructure/openbao"
_WALL_DEPLOYMENT = _OPENBAO_DIR / "controller/base/wall-deployment.yaml"
_INGRESS = _OPENBAO_DIR / "controller/base/ingress.yaml"


def test_no_file_under_openbao_names_the_platform_realm() -> None:
    offenders = [
        str(path.relative_to(_REPO_ROOT))
        for path in _OPENBAO_DIR.rglob("*")
        if path.is_file() and "rig-platform" in path.read_text()
    ]
    assert offenders == []


def test_the_wall_reads_its_issuer_from_the_secret_opi_writes() -> None:
    documents = list(yaml.safe_load_all(_WALL_DEPLOYMENT.read_text()))
    deployment = next(d for d in documents if d["kind"] == "Deployment")
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    issuer_env = next(entry for entry in container["env"] if entry["name"] == "OIDC_ISSUER_URL")

    assert "value" not in issuer_env
    assert issuer_env["valueFrom"]["secretKeyRef"] == {"name": "openbao-wall-oidc", "key": "OIDC_ISSUER_URL"}


def test_the_ingress_has_the_buffer_tuning_the_callback_needs() -> None:
    documents = list(yaml.safe_load_all(_INGRESS.read_text()))
    ingress = next(d for d in documents if d["kind"] == "Ingress")
    annotations = ingress["metadata"]["annotations"]

    assert annotations["nginx.ingress.kubernetes.io/proxy-buffer-size"] == "16k"
    assert annotations["nginx.ingress.kubernetes.io/proxy-buffers-number"] == "4"
