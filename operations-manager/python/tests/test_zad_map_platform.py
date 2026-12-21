"""De platformkaart: de generator leest de repo, en de plaat volgt het cluster.

``platform.json`` staat niet in de repo: elke image-build maakt hem uit de commit die
gebouwd wordt, omdat ``infrastructure/`` en ``features/`` niet in het image zitten. De
graaftests draaien daarom op de uitvoer van de generator op deze repo, niet op een bestand.
"""

from __future__ import annotations

import subprocess
import sys
from functools import cache
from pathlib import Path
from unittest.mock import patch

import pytest
from opi.core.config import settings
from opi.services.zad_map import platform as platform_module
from opi.services.zad_map.contract import Graph
from opi.services.zad_map.platform import current_cluster_folder, platform_graph

_SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import zad_map_platform  # noqa: E402
from zad_map_platform import ROOT, build, main  # noqa: E402


@cache
def _data() -> dict:
    return build(ROOT)


@pytest.mark.parametrize(
    ("cluster_manager", "folder"),
    [
        ("odcn-production", "odcn"),
        ("odcn-staging", "odcn-staging"),
        ("sandboxed-local", "sandboxed-local"),
        ("local", "sandboxed-local"),
        ("iets-onbekends", "sandboxed-local"),
    ],
)
def test_current_cluster_folder_maps_cluster_manager(
    monkeypatch: pytest.MonkeyPatch, cluster_manager: str, folder: str
) -> None:
    monkeypatch.setattr(settings, "CLUSTER_MANAGER", cluster_manager)
    assert current_cluster_folder() == folder


def _graph(cluster: str) -> Graph:
    with (
        patch("opi.services.zad_map.platform.current_cluster_folder", return_value=cluster),
        patch("opi.services.zad_map.platform._platform_data", return_value=_data()),
    ):
        return platform_graph()


def test_a_missing_file_gives_an_empty_map(tmp_path: Path) -> None:
    """Without the build step the map is empty, not a FileNotFoundError."""
    with patch.object(platform_module, "PLATFORM_JSON", tmp_path / "platform.json"):
        platform_module._platform_data.cache_clear()
        try:
            graph = platform_graph()
        finally:
            platform_module._platform_data.cache_clear()

    assert [node.id for node in graph.nodes] == ["opi"]
    Graph.model_validate(graph.as_json())


@pytest.mark.parametrize(
    ("cluster", "visible", "invisible"),
    [
        # Vault en pgAdmin staan in de odcn-kustomization uit, dus die hoef je daar niet
        # te zien; Forgejo bestaat alleen in de sandbox.
        ("odcn", "sys:keycloak", "sys:vault"),
        ("odcn", "sys:keycloak", "sys:pgadmin"),
        ("odcn", "sys:keycloak", "sys:forgejo"),
        ("sandboxed-local", "sys:forgejo", "sys:vault"),
    ],
)
def test_cluster_choice_decides_what_is_shown(cluster: str, visible: str, invisible: str) -> None:
    ids = {node.id for node in _graph(cluster).nodes}
    assert visible in ids
    assert invisible not in ids


def test_hub_and_groups_are_present() -> None:
    graph = _graph("odcn")
    assert any(node.id == "opi" and node.shape == "hub" for node in graph.nodes)
    groups = {group.id for group in graph.groups}
    assert {"L:zad", "L:gitops", "L:services", "L:network", "L:odcn"} <= groups
    # Een lijn vanaf de hub naar elk kader rechts, zonder label.
    from_hub = {edge.to: edge.label for edge in graph.edges if edge.from_ == "opi"}
    assert from_hub == {"L:gitops": "", "L:services": "", "L:network": ""}


def test_band_has_another_title_on_sandbox() -> None:
    band = lambda graph: next(group for group in graph.groups if group.band)  # noqa: E731
    assert band(_graph("odcn")).title == "Geleverd door ODCN"
    assert band(_graph("sandboxed-local")).title == "Cluster-fundament"
    # In de band is van buiten komen de norm, dus geen stippelrand.
    sandbox = _graph("sandboxed-local")
    assert all(node.state is None for node in sandbox.nodes if node.group == "L:odcn")


def test_output_validates_against_contract() -> None:
    Graph.model_validate(_graph("odcn").as_json())


def _mini_repo(root: Path) -> None:
    """Just enough repo for the generator: a cluster, an overlay, a connector import and a doc."""
    files = {
        "infrastructure/bootstrap/clusters/odcn/kustomization.yaml": "resources:\n  - ../../infrastructure/minio/\n",
        "infrastructure/bootstrap/infrastructure/minio/overlays/odcn/kustomization.yaml": "resources: []\n",
        "features/minio-opslag.md": "# MinIO-opslag\n",
        "operations-manager/python/opi/manager/minio_manager.py": "from opi.connectors.minio_mc import MinioMc\n",
    }
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)


def test_a_file_git_does_not_track_leaves_the_output_alone(tmp_path: Path) -> None:
    """Otherwise whatever happens to sit on disk decides what the map shows."""
    _mini_repo(tmp_path)
    expected = build(tmp_path)

    (tmp_path / "features/minio-aantekeningen.md").write_text("# Aantekeningen\n")
    (tmp_path / "operations-manager/python/opi/manager/klad.py").write_text(
        "from opi.connectors.minio_mc import MinioMc\n"
    )

    assert build(tmp_path) == expected


def test_main_leaves_an_up_to_date_file_untouched(tmp_path: Path) -> None:
    """Skaffold dev rebuilds on a changed file in the build context; an unconditional
    write would make every build trigger the next one."""
    output = tmp_path / "platform.json"
    with (
        patch.object(zad_map_platform, "build", return_value={"clusters": [], "systems": []}),
        patch.object(zad_map_platform, "OUTPUT", output),
    ):
        main()
        written_at = output.stat().st_mtime_ns
        main()

    assert output.stat().st_mtime_ns == written_at


def test_main_rewrites_a_file_that_is_out_of_date(tmp_path: Path) -> None:
    output = tmp_path / "platform.json"
    output.write_text("stale\n")
    with (
        patch.object(zad_map_platform, "build", return_value={"clusters": [], "systems": []}),
        patch.object(zad_map_platform, "OUTPUT", output),
    ):
        main()

    assert output.read_text() == zad_map_platform.as_text({"clusters": [], "systems": []})
