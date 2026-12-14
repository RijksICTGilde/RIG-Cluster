"""Sweep test projects past their age, and cluster resources without a project file.

Each E2E test deletes its project in a finalizer; ``cleanup_nameless_leftovers`` covers
creates that fail before the name appears. This sweeps the rest: deletes refused, runs killed,
or ArgoCD resources never pruned.

Delete only projects marked ``E2E_PROJECT_MARKER`` in the description, only if their file is
older than the threshold (default 24h) AND unchanged within it, and never a platform namespace.
Deletion is through the portal (the project FILE in ``zad-projects`` is the measure), because
the app-of-apps recreates applications from that file within seconds.

The cluster half only runs when it was handed the sandbox context, and never on an empty
project list: kubectl otherwise deletes in whatever cluster the shared kubeconfig points at.
"""

from __future__ import annotations

import argparse
import datetime
import json
import logging
import sys
from dataclasses import dataclass, field

import httpx
from opi.core.cluster_config import is_platform_namespace
from tests.e2e.conftest import (
    E2E_BASE_URL,
    E2E_PROJECT_MARKER,
    FORGEJO_PASSWORD,
    FORGEJO_PROJECTS_REPO,
    FORGEJO_URL,
    FORGEJO_USER,
    FORGEJO_VERIFY_SSL,
)
from tests.e2e.helpers import cluster
from tests.e2e.helpers.forgejo import ForgejoClient
from tests.e2e.helpers.weesprojecten import verwijder_weesproject

logger = logging.getLogger(__name__)

#: Age threshold: a day leaves every run of today untouched.
DEFAULT_MAX_AGE_HOURS = 24.0

#: Namespace where ArgoCD runs Applications and AppProjects.
ARGO_NAMESPACE = "rig-system"

#: Label OPI puts on every namespace it creates.
OPI_NAMESPACE_LABEL = "created-by=operations-manager"


@dataclass(frozen=True)
class SweptProject:
    """A project file in ``zad-projects``, as the sweep's selection reads it."""

    name: str
    is_test_project: bool
    created_at: datetime.datetime | None
    changed_at: datetime.datetime | None


@dataclass(frozen=True)
class ClusterLeftovers:
    """Cluster resources whose project no longer has a file."""

    namespaces: list[str] = field(default_factory=list)
    applications: list[str] = field(default_factory=list)
    appprojects: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.namespaces or self.applications or self.appprojects)


def select_projects(
    projects: list[SweptProject],
    *,
    now: datetime.datetime,
    max_age: datetime.timedelta,
) -> tuple[list[str], list[tuple[str, str]]]:
    """Split the projects into the names to delete and the names to keep with their reason."""
    delete: list[str] = []
    keep: list[tuple[str, str]] = []
    for project in sorted(projects, key=lambda p: p.name):
        reason = _reason_to_keep(project, now=now, max_age=max_age)
        if reason is None:
            delete.append(project.name)
        else:
            keep.append((project.name, reason))
    return delete, keep


def _reason_to_keep(project: SweptProject, *, now: datetime.datetime, max_age: datetime.timedelta) -> str | None:
    """Why this project stays, or None when nothing speaks against deleting it."""
    if not project.is_test_project:
        return f"no {E2E_PROJECT_MARKER} in its description"
    if project.created_at is None:
        return "no creation moment in the git history of its file"
    age = now - project.created_at
    if age < max_age:
        return f"created {_hours(age)} ago, under the threshold"
    if project.changed_at is not None and now - project.changed_at < max_age:
        return f"changed {_hours(now - project.changed_at)} ago, so it is in use"
    return None


def _hours(span: datetime.timedelta) -> str:
    return f"{span.total_seconds() / 3600:.1f}h"


def select_cluster_leftovers(
    *,
    namespaces: list[str],
    applications: list[tuple[str, str]],
    appprojects: list[tuple[str, str]],
    project_names: set[str],
) -> ClusterLeftovers:
    """The labelled resources whose project has no file left.

    ``namespaces`` are the names carrying ``created-by=operations-manager``; a namespace is
    a leftover when no living project name occurs in it, which is the same match
    ``cluster._project_namespaces`` uses the other way around. ``applications`` and
    ``appprojects`` are ``(name, project label)`` pairs; one without a label is the platform's
    own and is never touched.
    """
    return ClusterLeftovers(
        namespaces=sorted(
            name
            for name in namespaces
            if not is_platform_namespace(name) and not any(project in name for project in project_names)
        ),
        applications=sorted(name for name, project in applications if project and project not in project_names),
        appprojects=sorted(name for name, project in appprojects if project and project not in project_names),
    )


def collect_projects(forgejo: ForgejoClient) -> list[SweptProject]:
    """Read every project file in ``zad-projects`` with its marker and its git history."""
    projects: list[SweptProject] = []
    for name in sorted(forgejo.list_project_names()):
        data = forgejo.get_project_yaml(name) or {}
        created_at, changed_at = forgejo.project_file_history(name)
        projects.append(
            SweptProject(
                name=name,
                is_test_project=E2E_PROJECT_MARKER in str(data.get("description") or ""),
                created_at=created_at,
                changed_at=changed_at,
            )
        )
    return projects


def refusal_to_touch_the_cluster(context: str | None, project_names: set[str]) -> str | None:
    """Why the cluster half stays out of it, or None when it may run.

    A named context ties the cluster to the Forgejo the project list came from; an empty list
    (``list_project_names`` returns nothing on a 404) would make every labelled namespace a leftover.
    """
    if not context:
        return "no kube context was named, and the current one can be any cluster"
    if not project_names:
        return f"no project files were read from {FORGEJO_PROJECTS_REPO}"
    return None


def collect_cluster_leftovers(project_names: set[str], *, context: str | None) -> ClusterLeftovers:
    """Ask the cluster for its OPI-created resources and keep the ones without a project file."""
    refusal = refusal_to_touch_the_cluster(context, project_names)
    if refusal is not None:
        logger.info("Not sweeping the cluster: %s", refusal)
        return ClusterLeftovers()
    if not cluster.kubectl_available(context):
        logger.info("No reachable cluster, so nothing is swept there")
        return ClusterLeftovers()
    return select_cluster_leftovers(
        namespaces=_labelled_namespaces(context),
        applications=_labelled_by_project("applications", context),
        appprojects=_labelled_by_project("appprojects", context),
        project_names=project_names,
    )


def _labelled_namespaces(context: str) -> list[str]:
    items = cluster.get_json_strict("get", "namespaces", "-l", OPI_NAMESPACE_LABEL, context=context).get("items", [])
    return [item["metadata"]["name"] for item in items]


def _labelled_by_project(kind: str, context: str) -> list[tuple[str, str]]:
    """``(name, project label)`` for every resource of this kind in the ArgoCD namespace."""
    items = cluster.get_json_strict("get", kind, "-n", ARGO_NAMESPACE, context=context).get("items", [])
    return [
        (item["metadata"]["name"], str((item["metadata"].get("labels") or {}).get("project") or "")) for item in items
    ]


def remove_cluster_leftovers(leftovers: ClusterLeftovers, *, context: str) -> None:
    """Delete the leftovers, each on its own so one refusal does not stop the rest."""
    for name in leftovers.applications:
        cluster.delete_resource("application", name, "-n", ARGO_NAMESPACE, "--wait=false", context=context)
        cluster.clear_finalizers("application", name, ARGO_NAMESPACE, context=context)
    for name in leftovers.appprojects:
        cluster.delete_resource("appproject", name, "-n", ARGO_NAMESPACE, "--wait=false", context=context)
    for name in leftovers.namespaces:
        cluster.delete_resource("namespace", name, "--wait=false", context=context)


def sweep(
    base_url: str,
    forgejo: ForgejoClient,
    *,
    max_age: datetime.timedelta,
    kube_context: str | None = None,
    dry_run: bool = False,
    timeout: float = 600.0,
) -> int:
    """Sweep the sandbox and report what stayed behind, as a process exit code."""
    now = datetime.datetime.now(datetime.UTC)
    projects = collect_projects(forgejo)
    delete, keep = select_projects(projects, now=now, max_age=max_age)

    logger.info("%d projects in zad-projects, %d of them past %s", len(projects), len(delete), _hours(max_age))
    for name, reason in keep:
        logger.info("keeping '%s': %s", name, reason)

    stayed: list[str] = []
    for name in delete:
        if dry_run:
            logger.info("would delete '%s'", name)
            continue
        logger.info("deleting '%s'", name)
        try:
            gone = verwijder_weesproject(base_url, name, forgejo, timeout=timeout)
        except (RuntimeError, httpx.HTTPError, json.JSONDecodeError) as failure:
            logger.error("'%s' was not deleted: %s", name, failure)
            stayed.append(name)
            continue
        if not gone:
            stayed.append(name)

    remaining = forgejo.list_project_names() if not dry_run else {p.name for p in projects}
    leftovers = collect_cluster_leftovers(remaining, context=kube_context)
    if not leftovers:
        logger.info("No cluster resources without a project file")
    else:
        logger.info(
            "Without a project file: namespaces %s, applications %s, appprojects %s",
            leftovers.namespaces or "-",
            leftovers.applications or "-",
            leftovers.appprojects or "-",
        )
        if not dry_run and kube_context:
            remove_cluster_leftovers(leftovers, context=kube_context)

    if stayed:
        logger.error("Still in zad-projects: %s", ", ".join(stayed))
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tests.e2e.helpers.sweep",
        description="Remove the sandbox test projects past their age, and the resources without a project file.",
    )
    parser.add_argument("--base-url", default=E2E_BASE_URL or "https://zad.sandbox.rijksapp.dev")
    parser.add_argument(
        "--max-age-hours",
        type=float,
        default=DEFAULT_MAX_AGE_HOURS,
        help=f"how old a test project must be before it is swept (default {DEFAULT_MAX_AGE_HOURS:.0f})",
    )
    parser.add_argument(
        "--kube-context",
        default=None,
        help="the kube context of the sandbox; without it the cluster half is skipped",
    )
    parser.add_argument("--dry-run", action="store_true", help="say what would happen, change nothing")
    parser.add_argument("--timeout", type=float, default=600.0, help="wait per project (seconds)")
    arguments = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # Silence per-file reads
    forgejo = ForgejoClient(
        base_url=FORGEJO_URL,
        username=FORGEJO_USER,
        password=FORGEJO_PASSWORD,
        repo=FORGEJO_PROJECTS_REPO,
        verify_ssl=FORGEJO_VERIFY_SSL,
    )
    return sweep(
        arguments.base_url,
        forgejo,
        max_age=datetime.timedelta(hours=arguments.max_age_hours),
        kube_context=arguments.kube_context,
        dry_run=arguments.dry_run,
        timeout=arguments.timeout,
    )


if __name__ == "__main__":
    sys.exit(main())
