"""The wall mounts its alpha config in every overlay, with the URL of that cluster (RC-580).

Since this change the upstreams of the wall live in a config file in the base, handed out by
a ``configMapGenerator`` with a hash in its name. Two things can go wrong silently and only
show up on the cluster: an overlay that does not pick up the ConfigMap (the pod then does not
start), and the patch on ``WALL_URL``, which sits on an INDEX and so shifts as soon as the env
list of the wall changes. Staging or production would then get the URL of the sandbox, and the
redirect would go to the wrong cluster.

That is why this test renders the overlays instead of reading the patch files: only the render
shows what actually comes out.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]
_OVERLAYS = _REPO_ROOT / "infrastructure/bootstrap/infrastructure/openbao/controller/overlays"

#: The wall's own URL per cluster, where the callback from Keycloak comes back.
WALL_URL_PER_OVERLAY = {
    "sandboxed-local": "https://vault.sandbox.rijksapp.dev",
    "odcn-staging": "https://vault.staging.rijksapp.dev",
    "odcn": "https://vault.rijksapp.nl",
}


def _render(overlay: Path) -> list[dict[str, Any]]:
    if shutil.which("kustomize") is None:
        pytest.skip("kustomize ontbreekt")
    rendered = subprocess.run(
        ["kustomize", "build", str(overlay)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [document for document in yaml.safe_load_all(rendered) if document]


@pytest.fixture(scope="module")
def renders() -> dict[str, list[dict[str, Any]]]:
    return {overlay.name: _render(overlay) for overlay in sorted(_OVERLAYS.iterdir()) if overlay.is_dir()}


def test_every_overlay_is_rendered(renders: dict[str, list[dict[str, Any]]]) -> None:
    """Without this test the checks below report success over an empty list, and an overlay
    added later falls outside the guard unnoticed."""
    assert set(renders) == set(WALL_URL_PER_OVERLAY)


def _wall(documents: list[dict[str, Any]]) -> dict[str, Any]:
    return next(
        document
        for document in documents
        if document["kind"] == "Deployment" and document["metadata"]["name"] == "openbao-wall"
    )


@pytest.mark.parametrize("overlay", sorted(WALL_URL_PER_OVERLAY))
def test_the_wall_mounts_the_generated_config(overlay: str, renders: dict[str, list[dict[str, Any]]]) -> None:
    documents = renders[overlay]
    pod_spec = _wall(documents)["spec"]["template"]["spec"]
    volume = next(entry for entry in pod_spec["volumes"] if entry["name"] == "oauth2-config")
    config_maps = [document["metadata"]["name"] for document in documents if document["kind"] == "ConfigMap"]

    # With the hash of the generator behind it, so a change rolls the wall out again.
    assert volume["configMap"]["name"].startswith("openbao-wall-config-")
    assert volume["configMap"]["name"] in config_maps


@pytest.mark.parametrize("overlay", sorted(WALL_URL_PER_OVERLAY))
def test_the_wall_keeps_the_url_of_its_own_cluster(overlay: str, renders: dict[str, list[dict[str, Any]]]) -> None:
    container = _wall(renders[overlay])["spec"]["template"]["spec"]["containers"][0]
    wall_url = next(entry for entry in container["env"] if entry["name"] == "WALL_URL")

    assert wall_url["value"] == WALL_URL_PER_OVERLAY[overlay]
    assert "--redirect-url=$(WALL_URL)/oauth2/callback" in container["args"]
