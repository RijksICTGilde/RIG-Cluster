"""The expected-resource set: what the live project files legitimately claim.

One truth source for every caller that has to tell a live resource from an orphan: the
reconciliation purge (which refuses to purge anything in this set), the orphan sweep
(which classifies against it) and the provisioning round (which drops the marks of a
deployment that is back). It lives here, below ``opi.manager``, because all three layers
need it.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, NamedTuple

from opi.core.cluster_config import get_prefixed_namespace
from opi.utils.naming import (
    generate_argocd_application_name,
    generate_argocd_project_application_name,
    generate_backup_prefix,
    generate_bucket_name,
    generate_database_name,
    generate_deployment_manifests_resource_name,
    generate_minio_policy_name,
    generate_minio_username,
    generate_project_realm_name,
    get_backup_bucket_name,
    readonly_role_name,
)

if TYPE_CHECKING:
    from opi.services.project_file_handler import ProjectFileHandler

logger = logging.getLogger(__name__)

_LEGACY_DB_ALIASES = frozenset({"database", "postgresql"})
_LEGACY_MINIO_ALIASES = frozenset({"minio", "object-storage"})


class _ServiceGroup(NamedTuple):
    """The service types one resource family can be provisioned under, plus the names older
    project files used for them."""

    types: list[str]
    legacy_aliases: frozenset[str] = frozenset()


def _deployment_level_service_names(deployment: dict[str, Any]) -> set[str]:
    """Service names from the deployment-level ``services`` block.

    Both v1 projects and migrated v2 files carry these entries (they also
    hold the database generation metadata). Entries are plain strings,
    ``{reference: name, ...}`` dicts, or ``{name: {config}}`` dicts.
    """
    from opi.services.services import service_entry_name

    names: set[str] = set()
    services = deployment.get("services")
    if not isinstance(services, list):
        return names
    for svc in services:
        name = service_entry_name(svc)
        if name is not None:
            names.add(name)
    return names


def _deployment_uses(
    handler: ProjectFileHandler,
    project_data: dict[str, Any],
    deployment: dict[str, Any],
    group: _ServiceGroup,
) -> bool:
    """Check service usage via BOTH the catalog resolution and the deployment-level block.

    The expected set must err on the inclusive side: a service missed here makes
    a live resource look orphaned. ``deployment_uses_service`` resolves the
    schema-v2 truth (components/helm-charts/helmfiles); the deployment-level
    block covers v1 files and migration leftovers that are still authoritative
    for generation metadata.
    """
    if _deployment_level_service_names(deployment) & (set(group.types) | group.legacy_aliases):
        return True
    return handler.deployment_uses_service(project_data, deployment.get("name", ""), group.types)


def build_expected_resources(project_yamls: list[dict[str, Any]]) -> dict[str, set[tuple[str, str]]]:
    """Build a set of expected (resource_name, cluster) tuples from project YAML definitions.

    Uses (resource_name, cluster) tuples instead of bare resource names to avoid
    false matches when two clusters have resources with the same generated name.

    Services are resolved the same way the delete flow does it
    (``ProjectFileHandler.deployment_uses_service``: catalog components,
    helm-charts, helmfiles) plus the deployment-level services block, so the
    expected set works for v1, v2 and v2.2 project files alike.

    Args:
        project_yamls: List of parsed project YAML dicts.

    Returns:
        Dict mapping resource_type to a set of (resource_name, cluster) tuples.
    """
    from opi.services.project_file_handler import ProjectFileHandler
    from opi.services.services import ServiceType

    handler = ProjectFileHandler()
    db_group = _ServiceGroup(
        [ServiceType.POSTGRESQL_DATABASE.value, ServiceType.NAMESPACE_POSTGRESQL_DATABASE.value],
        _LEGACY_DB_ALIASES,
    )
    minio_group = _ServiceGroup([ServiceType.MINIO_STORAGE.value], _LEGACY_MINIO_ALIASES)
    # A group of its own next to minio's: both services name their bucket, identity and
    # policy with the same functions, so only the resource type says where one lives.
    seaweedfs_group = _ServiceGroup([ServiceType.SEAWEEDFS_STORAGE.value])

    # keycloak_client is intentionally absent: it is only ever marked through
    # the orphan-sweep confirm endpoint, which re-validates against a fresh sweep
    # before marking, so it relies on that gate rather than the purge-time unmark
    # re-protection that the resource types below get. Per-realm enumeration of
    # the clients a project legitimately owns has no cheap source here.
    expected: dict[str, set[tuple[str, str]]] = {
        "postgresql_database": set(),
        "postgresql_user": set(),
        "minio_bucket": set(),
        "minio_user": set(),
        "minio_policy": set(),
        "seaweedfs_bucket": set(),
        "seaweedfs_user": set(),
        "seaweedfs_policy": set(),
        "backup_data": set(),
        "namespace": set(),
        "deployment_manifests": set(),
        "keycloak_realm": set(),
        "argocd_application": set(),
    }

    for project in project_yamls:
        project_name = project.get("name", "")
        for deployment in project.get("deployments", []):
            deployment_name = deployment.get("name", "")
            cluster = deployment.get("cluster", "")

            if _deployment_uses(handler, project, deployment, db_group):
                # The database name carries the clone/restore generation suffix
                # (_vN); the username never does (see DatabaseManager). The
                # generation is stored under whichever DB service the deployment
                # uses, central (POSTGRESQL_DATABASE) or in-namespace
                # (NAMESPACE_POSTGRESQL_DATABASE), so resolve against both,
                # otherwise a cloned namespace-postgres DB resolves to its base
                # name and its live _vN database falls out of the expected set.
                generation = handler.get_deployment_service_generation(
                    project, deployment_name, ServiceType.POSTGRESQL_DATABASE.value
                )
                if generation is None:
                    generation = handler.get_deployment_service_generation(
                        project, deployment_name, ServiceType.NAMESPACE_POSTGRESQL_DATABASE.value
                    )
                db_name = generate_database_name(project_name, deployment_name, generation)
                expected["postgresql_database"].add((db_name, cluster))
                db_user = generate_database_name(project_name, deployment_name)
                expected["postgresql_user"].add((db_user, cluster))
                expected["postgresql_user"].add((readonly_role_name(db_user), cluster))

            if _deployment_uses(handler, project, deployment, minio_group):
                expected["minio_bucket"].add((generate_bucket_name(project_name, deployment_name), cluster))
                expected["minio_user"].add((generate_minio_username(project_name, deployment_name), cluster))
                expected["minio_policy"].add((generate_minio_policy_name(project_name, deployment_name), cluster))

            if _deployment_uses(handler, project, deployment, seaweedfs_group):
                expected["seaweedfs_bucket"].add((generate_bucket_name(project_name, deployment_name), cluster))
                expected["seaweedfs_user"].add((generate_minio_username(project_name, deployment_name), cluster))
                expected["seaweedfs_policy"].add((generate_minio_policy_name(project_name, deployment_name), cluster))

            if cluster:
                expected["deployment_manifests"].add(
                    (generate_deployment_manifests_resource_name(cluster, project_name, deployment_name), cluster)
                )
                expected["keycloak_realm"].add((generate_project_realm_name(project_name, cluster), cluster))
                # Both Applications of this deployment's cluster: the one of the deployment
                # itself, and the project level that only leaves with the last deployment.
                expected["argocd_application"].add(
                    (generate_argocd_application_name(project_name, deployment_name), cluster)
                )
                expected["argocd_application"].add((generate_argocd_project_application_name(project_name), cluster))

            # Must match the resource name the marking side writes. Both marks are made
            # only for a deployment that declares a namespace, so the same guard holds here.
            base_namespace = deployment.get("namespace", "")
            if base_namespace and cluster:
                namespace = get_prefixed_namespace(cluster, base_namespace)
                backup_bucket = get_backup_bucket_name(project_name, cluster)
                backup_prefix = generate_backup_prefix(cluster, namespace)
                expected["backup_data"].add((f"{backup_bucket}/{backup_prefix}", cluster))
                expected["namespace"].add((namespace, cluster))

    return expected
