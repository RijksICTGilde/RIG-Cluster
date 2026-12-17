"""Shared parts of the deployment-removal tests: the request object and the argo folder.

The project-file path hands the deployment in from the previous file and runs in force
mode. Without this helper every test would repeat that request object, and every test that
measures the GitOps repo would write that folder again.
"""

import os
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import yaml
from opi.manager.project.deployment_removal import DeploymentRemoval, RemovalTrigger, remove_deployment
from opi.utils.naming import (
    generate_argocd_application_name,
    generate_argocd_appproject_prefix,
    generate_argocd_project_application_name,
    generate_argocd_repository_secret_name,
    generate_gitops_argocd_application_path,
    get_output_filename_from_template,
)
from opi.utils.sops import sops_filenames

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from opi.manager.delete_project_manager import DeleteProjectManager


def write_argo_project_folder(
    working_dir: Path, cluster: str, project: str, namespace: str, deployments: Iterable[str]
) -> Path:
    """The argo project folder as the creation leaves it, written with the real names.

    One Application per deployment, the project application, and the AppProject both name.
    """
    project_dir = working_dir / cluster / project
    project_dir.mkdir(parents=True)
    appproject_name = generate_argocd_appproject_prefix(project, namespace)

    (project_dir / get_output_filename_from_template("argocd-appproject.yaml.jinja", appproject_name)).write_text(
        yaml.safe_dump({"kind": "AppProject", "metadata": {"name": appproject_name}})
    )
    applications = {
        generate_gitops_argocd_application_path(cluster, project, name): generate_argocd_application_name(project, name)
        for name in deployments
    }
    project_app_name = generate_argocd_project_application_name(project)
    applications[
        os.path.join(
            cluster, project, get_output_filename_from_template("argocd-application.yaml.jinja", project_app_name)
        )
    ] = project_app_name
    for path, name in applications.items():
        (working_dir / path).write_text(
            yaml.safe_dump({"kind": "Application", "metadata": {"name": name}, "spec": {"project": appproject_name}})
        )
    return project_dir


def repository_secret_paths(project_dir: Path, project: str, repository: str) -> list[Path]:
    """The encrypted repository secrets of this repository, named as its writer names them."""
    secret_name = generate_argocd_repository_secret_name(project, repository)
    return [
        project_dir / sops_filenames(get_output_filename_from_template(template, secret_name)).encrypted
        for template in ("argo-repository-https.yaml.jinja", "argo-repository.yaml.jinja")
    ]


async def remove_from_project_file_edit(
    manager: DeleteProjectManager,
    project_name: str,
    deployment: dict[str, Any],
    project_data: dict[str, Any],
    marked_for_deletion_service: Any = None,
    previous_yaml: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Remove ``deployment`` as a project-file edit, and answer the result dictionary."""
    request = DeploymentRemoval(
        project_name=project_name,
        deployment_name=deployment.get("name", "unknown"),
        trigger=RemovalTrigger.PROJECT_FILE_EDIT,
        deployment=deployment,
        project_data=project_data,
        previous_project_data=previous_yaml,
        force=True,
    )
    with patch(
        "opi.manager.project.deployment_removal.marking_service",
        AsyncMock(return_value=marked_for_deletion_service),
    ):
        return (await remove_deployment(request, manager)).details
