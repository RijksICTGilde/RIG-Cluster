"""OPI's own Deployment carries the projected service-account token it logs in to the
vault with (RC-542): there is no static management token any more, so this volume is the
only way in.

The mount path and the audience exist twice, once in the manifest and once in
``opi/core/config.py``, and nothing typechecks that the two still agree. A patch that
changes one without the other leaves OPI logging in against a path or audience that the
JWT role in OpenBao's self-initialization was never bound to.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from opi.core.config import settings

_REPO_ROOT = Path(__file__).resolve().parents[3]
_OPI_KUSTOMIZE = _REPO_ROOT / "bootstrap/rig-system/kustomize/operations-manager"


def _overlays(tmp_path: Path) -> Path:
    """Copy of the kustomize tree without the SOPS generators, which ask for a key."""
    if shutil.which("kustomize") is None:
        pytest.skip("kustomize is missing")
    copy = tmp_path / "operations-manager"
    shutil.copytree(_OPI_KUSTOMIZE, copy)
    for kustomization in (copy / "overlays").glob("*/kustomization.yaml"):
        document = yaml.safe_load(kustomization.read_text())
        if document.pop("generators", None):
            kustomization.write_text(yaml.safe_dump(document))
    return copy / "overlays"


def _deployment(overlay: Path) -> dict[str, Any]:
    rendered = subprocess.run(
        ["kustomize", "build", str(overlay), "--load-restrictor", "LoadRestrictionsNone"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return next(
        document
        for document in yaml.safe_load_all(rendered)
        if document and document["kind"] == "Deployment" and document["metadata"]["name"] == "operations-manager"
    )


@pytest.fixture(scope="module")
def deployment_per_overlay(tmp_path_factory: pytest.TempPathFactory) -> dict[str, dict[str, Any]]:
    overlays = _overlays(tmp_path_factory.mktemp("opi-overlays"))
    return {overlay.name: _deployment(overlay) for overlay in sorted(overlays.iterdir()) if overlay.is_dir()}


def test_every_overlay_is_rendered(deployment_per_overlay: dict[str, dict[str, Any]]) -> None:
    """Without this check the assertions below would pass vacuously over an empty dict, and
    a new overlay would silently fall outside this gate."""
    assert set(deployment_per_overlay) == {
        "odcn-production",
        "odcn-staging",
        "sandboxed-local",
        "sandboxed-local-debug",
        "sandboxed-local-dev",
    }, f"rendered: {sorted(deployment_per_overlay)}"


def test_every_overlay_mounts_the_token_on_the_directory_from_settings(
    deployment_per_overlay: dict[str, dict[str, Any]],
) -> None:
    expected_dir = str(Path(settings.OPENBAO_TOKEN_FILE).parent)
    for name, deployment in deployment_per_overlay.items():
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        mount = next(m for m in container["volumeMounts"] if m["name"] == "openbao-token")
        assert mount["mountPath"] == expected_dir, f"{name} mounts on {mount['mountPath']!r}"
        assert mount.get("readOnly") is True, f"{name} mount is not read-only"


def test_every_overlay_asks_for_the_audience_from_settings(deployment_per_overlay: dict[str, dict[str, Any]]) -> None:
    for name, deployment in deployment_per_overlay.items():
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        mount = next(m for m in container["volumeMounts"] if m["name"] == "openbao-token")
        volume = next(v for v in deployment["spec"]["template"]["spec"]["volumes"] if v["name"] == "openbao-token")
        source = volume["projected"]["sources"][0]["serviceAccountToken"]

        assert source["audience"] == settings.OPENBAO_TOKEN_AUDIENCE, f"{name} asks for audience {source['audience']!r}"
        assert str(Path(mount["mountPath"]) / source["path"]) == settings.OPENBAO_TOKEN_FILE, (
            f"{name} does not write the token at OPENBAO_TOKEN_FILE"
        )
