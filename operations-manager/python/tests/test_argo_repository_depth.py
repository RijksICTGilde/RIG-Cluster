"""Every repository secret OPI writes asks ArgoCD for a shallow clone.

The repo-server keeps one clone per repository URL per replica, and every project has its own
URL, so the clones grow with the number of projects. ``depth: "1"`` makes each of them fetch
only the commit it renders. It is not a setting: a user cannot choose the depth.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.core.config import settings
from opi.generation.manifests import ManifestGenerator
from opi.manager.argo_manager import ArgoManager
from opi.utils.naming import get_output_filename_from_template
from opi.utils.yaml_util import load_yaml_from_string

GITHUB_URL = "https://github.com/example/app.git"
FORGEJO_URL = "https://forgejo.sandbox.rijksapp.dev/rig-admin/zad-deployments.git"


def _repository(url: str) -> dict[str, Any]:
    return {"name": "main-repo", "url": url, "username": "git", "password": "a-token"}


async def _render(tmp_path: Path, template_name: str, url: str, project: str = "demo") -> dict[str, Any]:
    """The secret as OPI writes it: the real variables through the real template."""
    manager = ArgoManager(MagicMock())
    variables = await manager.prepare_repository_variables(
        name="demo-main-repo",
        namespace="rig-system",
        repository=_repository(url),
        repo_type="git",
        project_name=project,
    )
    path = ManifestGenerator().create_manifest_file(
        template_path=str(Path(settings.MANIFESTS_PATH) / template_name),
        values=variables,
        output_dir=str(tmp_path),
        output_filename=get_output_filename_from_template(template_name, "demo-main-repo"),
    )
    document = load_yaml_from_string(Path(path).read_text())
    assert isinstance(document, dict)
    return document


@pytest.mark.asyncio
async def test_https_repository_secret_carries_depth_one(tmp_path: Path) -> None:
    document = await _render(tmp_path, "argo-repository-https.yaml.jinja", GITHUB_URL)

    assert document["stringData"]["depth"] == "1"
    assert isinstance(document["stringData"]["depth"], str), "a bare 1 makes the Secret invalid for Kubernetes"
    assert document["stringData"]["url"] == "https://demo@github.com/example/app.git"


@pytest.mark.asyncio
async def test_ssh_repository_secret_carries_depth_one(tmp_path: Path) -> None:
    document = await _render(tmp_path, "argo-repository.yaml.jinja", "ssh://git@github.com/example/app.git")

    assert document["stringData"]["depth"] == "1"
    assert isinstance(document["stringData"]["depth"], str)


@pytest.mark.asyncio
async def test_forgejo_url_stays_shared_and_shallow(tmp_path: Path) -> None:
    """An unknown host keeps its URL, so those projects share one clone, and it is shallow too."""
    document = await _render(tmp_path, "argo-repository-https.yaml.jinja", FORGEJO_URL)

    assert document["stringData"]["url"] == FORGEJO_URL
    assert document["stringData"]["depth"] == "1"


@pytest.mark.asyncio
async def test_infrastructure_repository_secret_carries_depth_one(tmp_path: Path) -> None:
    """The infrastructure secret holds the same URL, so ArgoCD picks either: both need the depth."""
    project_manager = MagicMock()
    project_manager.get_name = AsyncMock(return_value="demo")
    project_manager.get_argo_workspace = AsyncMock(
        return_value=MagicMock(get_working_dir=AsyncMock(return_value=str(tmp_path)))
    )
    project_manager._manifest_generator = ManifestGenerator()
    manager = ArgoManager(project_manager)

    async def _run(_message: str, mutation: Any) -> None:
        await mutation()

    with (
        patch("opi.manager.argo_manager.encrypt_to_sops_files_or_fail"),
        patch.object(manager, "_mutate_and_push_argo", side_effect=_run),
    ):
        assert await manager.create_infrastructure_application(
            {"repositories": [{"name": "main-repo", "url": GITHUB_URL, "path": "."}]}, {}, "odcn-production"
        )

    secrets = list(tmp_path.rglob("*repository*.to-sops.yaml"))
    assert len(secrets) == 1, f"expected one infrastructure repository secret, found {secrets}"
    document = load_yaml_from_string(secrets[0].read_text())
    assert isinstance(document, dict)
    assert document["stringData"]["depth"] == "1"
