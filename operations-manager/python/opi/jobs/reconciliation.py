"""Reconciliation job for cleaning up orphaned resources.

Compares expected resources (derived from project YAML files) against actual
resources and the ``marked_for_deletion`` table. Resources that are both
orphaned AND marked past the configurable grace period are purged.

Deletion ordering:
1. PostgreSQL databases and users (external to cluster)
2. MinIO and SeaweedFS buckets, users, and policies (external to cluster)
3. Backup data (S3 prefixes/buckets on backup destination)
4. PVCs (require namespace to still exist)
5. Namespaces (only when all conditions are met)
"""

import asyncio
import logging
import os
import re
import shutil
from typing import TYPE_CHECKING, Any

from opi.connectors.kopia import KopiaConnectionError, KopiaExecutionError
from opi.connectors.minio_mc import MinioConnector, create_minio_connector
from opi.connectors.seaweedfs_shell import SeaweedfsConnector, create_seaweedfs_connector
from opi.core.config import settings
from opi.jobs.shared_postgres import SharedPostgresServers, shared_postgres_servers
from opi.manager.backup.offsite import remove_offsite_prefix
from opi.services.audit import subject_of
from opi.services.expected_resources import build_expected_resources
from opi.services.mark_audit import record_mark_outcome, set_run
from opi.services.marked_for_deletion_service import MarkedForDeletionService
from opi.services.project_store import get_project_store

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from opi.connectors.postgres import PostgresConnector
    from opi.manager.keycloak_manager import RealmCleanupResult

logger = logging.getLogger(__name__)


#: The resource types of seaweedfs-storage, in the order they have to go: first the
#: permission, then the identity, then the data.
_SEAWEEDFS_RESOURCE_TYPES = ("seaweedfs_policy", "seaweedfs_user", "seaweedfs_bucket")


async def cleanup_project(
    project_name: str,
    grace_period_days: int | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Purge expired marked resources for a specific project.

    This is the public entry point for project-scoped cleanup, used by the
    admin API. It reuses the same purge helpers as the full reconciliation job.

    Args:
        project_name: Project whose expired marks should be purged.
        grace_period_days: Override for the grace period. Uses config default if None.
        dry_run: If True, log actions but do not actually purge resources.

    Returns:
        Summary dict with purged/error lists.
    """
    if grace_period_days is None:
        grace_period_days = settings.DELETION_GRACE_PERIOD_DAYS
    set_run(grace_period_days, dry_run)

    service = MarkedForDeletionService()

    project_expired = await service.get_expired_marks(grace_period_days, project_name=project_name)

    results: dict[str, Any] = {
        "project_name": project_name,
        "grace_period_days": grace_period_days,
        "dry_run": dry_run,
        "purged": [],
        "errors": [],
    }

    if not project_expired:
        return results

    # Same expected-set protection as the full reconcile: a mark whose
    # resource is back in the project YAMLs must never be purged.

    all_projects = get_project_store().get_all()
    expected = build_expected_resources([p.data for p in all_projects if p.data])

    await _purge_marks(project_expired, service, results, dry_run, expected=expected)

    logger.info(
        "Cleanup for project '%s': purged=%d, marked=%d, waiting=%d, errors=%d, dry_run=%s",
        project_name,
        len(results["purged"]),
        len(results.get("marked", [])),
        len(results.get("waiting", [])),
        len(results["errors"]),
        dry_run,
    )

    return results


async def _purge_marks(
    marks: list[dict],
    service: MarkedForDeletionService,
    results: dict[str, Any],
    dry_run: bool,
    expected: dict[str, set[tuple[str, str]]] | None = None,
) -> None:
    """Purge a list of marks in the correct dependency order.

    Shared by both ``reconcile()`` and ``cleanup_project()``.

    When *expected* is given, marks whose resource is in the current expected
    set are unmarked instead of purged — re-checked here, at purge time, so a
    service that was deselected and later re-added can never lose its resource
    even if the mark survived (the waggl-9et scenario).
    """
    if expected is not None:
        protected = [m for m in marks if (m["resource_name"], m["cluster"]) in expected.get(m["resource_type"], set())]
        if protected:
            results.setdefault("unmarked", [])
            for mark in protected:
                logger.warning(
                    "Refusing to purge %s '%s' (cluster %s): resource is in the current expected set - unmarking",
                    mark["resource_type"],
                    mark["resource_name"],
                    mark["cluster"],
                )
                if not dry_run:
                    await service.delete_mark(mark["id"])
                    await record_mark_outcome(mark, "unmarked")
                results["unmarked"].append(
                    {"type": mark["resource_type"], "name": mark["resource_name"], "cluster": mark["cluster"]}
                )
            marks = [m for m in marks if m not in protected]

    # Group by type for ordered deletion
    db_marks = [m for m in marks if m["resource_type"] == "postgresql_database"]
    db_user_marks = [m for m in marks if m["resource_type"] == "postgresql_user"]
    readonly_marks = [m for m in db_user_marks if (m.get("metadata") or {}).get("readonly_of")]
    owner_marks = [m for m in db_user_marks if m not in readonly_marks]
    bucket_marks = [m for m in marks if m["resource_type"] == "minio_bucket"]
    minio_user_marks = [m for m in marks if m["resource_type"] == "minio_user"]
    minio_policy_marks = [m for m in marks if m["resource_type"] == "minio_policy"]
    namespace_marks = [m for m in marks if m["resource_type"] == "namespace"]
    backup_marks = [m for m in marks if m["resource_type"] == "backup_data"]

    # PostgreSQL databases and users, on whichever shared server holds them: a project on
    # PostgreSQL 18 has its database on the other cluster, and purging the mark against the
    # server that never had it would leave the database behind.
    if db_marks or db_user_marks:
        try:
            servers = shared_postgres_servers()
            await servers.load_inventory()
            results["errors"].extend(servers.errors)
            for mark in db_marks:
                await _purge_on_holder(servers, mark, _purge_postgres_database, service, results, dry_run)
            existing_marks = (
                {(m["resource_type"], m["resource_name"], m["cluster"]) for m in await service.get_all_marks()}
                if db_user_marks
                else set()
            )
            for mark in owner_marks:
                if await _defer_user_owning_databases(
                    servers, mark, service, results, dry_run, expected, existing_marks
                ):
                    continue
                await _purge_on_holder(servers, mark, _purge_postgres_user, service, results, dry_run, of_roles=True)
            # After the owners: the role's SELECT grants live in the owner's databases, so
            # DROP ROLE only succeeds once those are gone.
            for mark in readonly_marks:
                await _purge_readonly_role(servers, mark, service, results, dry_run)
        except Exception as e:
            error_msg = f"Failed to initialize PostgreSQL connector for purge: {e}"
            logger.exception(error_msg)
            results["errors"].append(error_msg)

    # MinIO resources: users before policies, because MinIO refuses to remove a policy that
    # is still attached to a user. Then buckets.
    if minio_policy_marks or minio_user_marks or bucket_marks:
        try:
            minio_conn = create_minio_connector()
            alias = "default-minio"
            from opi.core.cluster_config import get_minio_host, get_minio_port

            # This instance only manages its own cluster, so that is the one to configure
            # the alias against. A None here makes get_cluster_config raise, and the except
            # below swallows that as "failed to initialize".
            minio_host = get_minio_host(settings.CLUSTER_MANAGER)
            minio_port = get_minio_port(settings.CLUSTER_MANAGER)
            await minio_conn.configure_alias(
                alias,
                f"{minio_host}:{minio_port}",
                settings.MINIO_ADMIN_ACCESS_KEY,
                settings.MINIO_ADMIN_SECRET_KEY,
                secure=settings.MINIO_USE_TLS,
            )

            for mark in minio_user_marks:
                await _purge_minio_user(minio_conn, alias, mark, service, results, dry_run)
            for mark in minio_policy_marks:
                await _purge_minio_policy(minio_conn, alias, mark, service, results, dry_run)
            for mark in bucket_marks:
                await _purge_minio_bucket(minio_conn, alias, mark, service, results, dry_run)
        except Exception as e:
            error_msg = f"Failed to initialize MinIO connector for purge: {e}"
            logger.exception(error_msg)
            results["errors"].append(error_msg)

    # SeaweedFS resources, in the order policy, identity, bucket. Only on a
    # cluster that provides the service; elsewhere there are no marks either.
    seaweedfs_marks = [m for m in marks if m["resource_type"] in _SEAWEEDFS_RESOURCE_TYPES]
    if seaweedfs_marks and SeaweedfsConnector.is_configured():
        seaweedfs_conn = create_seaweedfs_connector()
        for resource_type in _SEAWEEDFS_RESOURCE_TYPES:
            for mark in (m for m in seaweedfs_marks if m["resource_type"] == resource_type):
                await _purge_seaweedfs_resource(seaweedfs_conn, mark, service, results, dry_run)

    # Keycloak clients and realms (confirmed orphans from the service-orphan sweep). The
    # client first: deleting the realm takes its clients with it.
    keycloak_client_marks = [m for m in marks if m["resource_type"] == "keycloak_client"]
    for mark in keycloak_client_marks:
        await _purge_keycloak_client(mark, service, results, dry_run)

    keycloak_realm_marks = [m for m in marks if m["resource_type"] == "keycloak_realm"]
    for mark in keycloak_realm_marks:
        await _purge_keycloak_realm(mark, service, results, dry_run)

    # Backup data (Kopia snapshots)
    for mark in backup_marks:
        await _purge_backup_data(mark, service, results, dry_run)

    # PVCs (remove manifest from git, regenerate kustomization, let ArgoCD prune)
    pvc_marks = [m for m in marks if m["resource_type"] == "pvc"]
    for mark in pvc_marks:
        await _purge_pvc(mark, service, results, dry_run)

    # Deployment manifests (deferred from failed ArgoCD app deletion)
    manifest_marks = [m for m in marks if m["resource_type"] == "deployment_manifests"]
    for mark in manifest_marks:
        await _purge_deployment_manifests(mark, service, results, dry_run)

    # ArgoCD Applications (confirmed orphans from the sweep), before the namespaces: the
    # Application deploys INTO a namespace, so it goes first.
    for mark in (m for m in marks if m["resource_type"] == "argocd_application"):
        await _purge_argocd_application(mark, service, results, dry_run)

    # Namespaces (only when all conditions met)
    for mark in namespace_marks:
        await _purge_namespace(mark, service, results, dry_run)


async def reconcile(
    project_yamls: list[dict[str, Any]],
    grace_period_days: int | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Unmark what is back in the project YAMLs, then purge the marks past the grace period.

    Orphan detection is not part of this run; see the comment at the end of the function.
    ``grace_period_days`` falls back to the configured default, and ``dry_run`` logs the
    actions without purging. Returns a summary per action.
    """
    if grace_period_days is None:
        grace_period_days = settings.DELETION_GRACE_PERIOD_DAYS
    set_run(grace_period_days, dry_run)

    service = MarkedForDeletionService()
    expected = build_expected_resources(project_yamls)

    results: dict[str, Any] = {
        "purged": [],
        "marked": [],
        "unmarked": [],
        "errors": [],
        "dry_run": dry_run,
    }

    all_marks = await service.get_all_marks()
    for mark in all_marks:
        rtype = mark["resource_type"]
        rname = mark["resource_name"]
        cluster = mark["cluster"]

        if rtype in expected and (rname, cluster) in expected[rtype]:
            logger.info(
                "Resource %s '%s' on cluster '%s' is back in expected set - unmarking (restored via git revert?)",
                rtype,
                rname,
                cluster,
            )
            if not dry_run:
                await service.unmark_resource(rtype, rname, cluster)
                await record_mark_outcome(mark, "unmarked")
            results["unmarked"].append({"type": rtype, "name": rname, "cluster": cluster})

    expired_marks = await service.get_expired_marks(grace_period_days)
    await _purge_marks(expired_marks, service, results, dry_run, expected=expected)

    # Orphan detection is deliberately NOT automated here. Actual-resource scanning lives
    # in opi.jobs.service_orphan_sweep: GET /api/v2/admin/orphans/report produces a
    # classified inventory, POST /api/v2/admin/orphans/confirm marks human-confirmed
    # candidates, and this job purges them past the grace period. Auto-marking from a scan
    # is forbidden: a wrong expected set would schedule live resources for deletion.

    logger.info(
        "Reconciliation complete: purged=%d, marked=%d, unmarked=%d, waiting=%d, errors=%d",
        len(results["purged"]),
        len(results["marked"]),
        len(results["unmarked"]),
        len(results.get("waiting", [])),
        len(results["errors"]),
    )

    return results


async def _purge_on_holder(
    servers: SharedPostgresServers,
    mark: dict,
    purge: Callable[[PostgresConnector, dict, MarkedForDeletionService, dict[str, list], bool], Awaitable[None]],
    service: MarkedForDeletionService,
    results: dict[str, list],
    dry_run: bool,
    of_roles: bool = False,
) -> None:
    """Purge one mark against the shared server that holds its resource.

    A server that did not answer makes the holder unknown, and then the mark is left for the
    next run: purging it elsewhere would delete the administration of a live resource.
    """
    holder = servers.holder(mark["resource_name"], of_roles=of_roles)
    if holder is None:
        logger.warning(
            "Skipping purge of %s '%s': a shared PostgreSQL did not answer, so its server is unknown",
            mark["resource_type"],
            mark["resource_name"],
        )
        return
    await purge(holder.connector, mark, service, results, dry_run)


async def _purge_postgres_database(
    connector: PostgresConnector,
    mark: dict,
    service: MarkedForDeletionService,
    results: dict[str, list],
    dry_run: bool,
) -> None:
    """Purge a PostgreSQL database that has passed the grace period.

    Refuses when the database has active connections: a marked-but-in-use
    database means our administration is out of sync with reality, and
    ``delete_database`` would terminate those connections before dropping.
    The mark is kept and reported for investigation instead.
    """
    db_name = mark["resource_name"]
    try:
        active = await connector.count_active_connections(db_name)
        if active > 0:
            msg = (
                f"Refusing to purge PostgreSQL database '{db_name}': "
                f"{active} active connection(s) - marked but in use, investigate before deleting"
            )
            logger.warning(msg)
            results.setdefault("refused", []).append({"type": "postgresql_database", "name": db_name, "reason": msg})
            await record_mark_outcome(mark, "refused", cause="active-connections")
            return

        if dry_run:
            logger.info("[DRY RUN] Would purge PostgreSQL database: %s", db_name)
        else:
            await connector.delete_database(db_name)
            await service.delete_mark(mark["id"])
            await record_mark_outcome(mark, "purged")
            logger.info("Purged PostgreSQL database: %s", db_name)
        results["purged"].append({"type": "postgresql_database", "name": db_name})
    except Exception as e:
        error_msg = f"Failed to purge PostgreSQL database '{db_name}': {e}"
        logger.exception(error_msg)
        results["errors"].append(error_msg)
        await record_mark_outcome(mark, "refused", cause="error")


async def _defer_user_owning_databases(
    servers: SharedPostgresServers,
    mark: dict,
    service: MarkedForDeletionService,
    results: dict[str, Any],
    dry_run: bool,
    expected: dict[str, set[tuple[str, str]]] | None,
    existing_marks: set[tuple[str, str, str]],
) -> bool:
    """Whether the user keeps its mark because it still owns databases, and mark those.

    ``DROP USER`` fails on a role that still owns a database, so the purge would report the
    same error every night. A database that is unmistakably this user's own, by owner and by
    name, is marked here and goes in its own grace period; anything else is left for a human.
    """
    username = mark["resource_name"]
    holder = servers.holder(username, of_roles=True)
    if holder is None:
        return False

    purged_this_run = {p["name"] for p in results["purged"] if p["type"] == "postgresql_database"}
    owned = {name for name, owner in (holder.database_owners or {}).items() if owner == username} - purged_this_run
    if not owned:
        return False

    cluster = mark["cluster"]
    expected_databases = (expected or {}).get("postgresql_database", set())
    own_name = re.compile(rf"^{re.escape(username)}(_v\d+)?$")
    to_mark = sorted(
        name
        for name in owned
        if own_name.match(name)
        and (name, cluster) not in expected_databases
        and ("postgresql_database", name, cluster) not in existing_marks
    )

    for name in to_mark:
        if not dry_run:
            await service.mark_resource(
                resource_type="postgresql_database",
                resource_name=name,
                project_name=mark["project_name"],
                deployment_name=mark["deployment_name"],
                cluster=cluster,
                metadata={"server": holder.host, "marked_by": "reconciliation", "owner_mark": mark["id"]},
            )
        results.setdefault("marked", []).append({"type": "postgresql_database", "name": name, "cluster": cluster})

    logger.warning(
        "Keeping PostgreSQL user '%s': it still owns %d database(s), %d of which are now marked for deletion",
        username,
        len(owned),
        len(to_mark),
    )
    results.setdefault("waiting", []).append(
        {"type": "postgresql_user", "name": username, "cluster": cluster, "databases_owned": len(owned)}
    )
    return True


async def _purge_postgres_user(
    connector: PostgresConnector,
    mark: dict,
    service: MarkedForDeletionService,
    results: dict[str, list],
    dry_run: bool,
) -> None:
    """Purge a PostgreSQL user that has passed the grace period."""
    username = mark["resource_name"]
    try:
        if dry_run:
            logger.info("[DRY RUN] Would purge PostgreSQL user: %s", username)
        else:
            await connector.delete_user(username)
            await service.delete_mark(mark["id"])
            await record_mark_outcome(mark, "purged")
            logger.info("Purged PostgreSQL user: %s", username)
        results["purged"].append({"type": "postgresql_user", "name": username})
    except Exception as e:
        error_msg = f"Failed to purge PostgreSQL user '{username}': {e}"
        logger.exception(error_msg)
        results["errors"].append(error_msg)
        await record_mark_outcome(mark, "refused", cause="error")


async def _purge_readonly_role(
    servers: SharedPostgresServers,
    mark: dict,
    service: MarkedForDeletionService,
    results: dict[str, Any],
    dry_run: bool,
) -> None:
    """Purge the read-only companion role of a database user, once its owner is gone.

    The role holds SELECT in the owner's databases, so it waits for the owner; an open
    connection on the role means our administration is out of sync and the mark is kept.
    """
    role_name = mark["resource_name"]
    owner = (mark.get("metadata") or {}).get("readonly_of", "")
    holder = servers.holder(role_name, of_roles=True)
    if holder is None:
        logger.warning(
            "Skipping purge of read-only role '%s': a shared PostgreSQL did not answer, so its server is unknown",
            role_name,
        )
        return

    purged_users = {p["name"] for p in results["purged"] if p["type"] == "postgresql_user"}
    if owner in (holder.roles or set()) and owner not in purged_users:
        logger.warning("Keeping read-only role '%s': its owner has not been purged yet", role_name)
        results.setdefault("waiting", []).append(
            {"type": "postgresql_user", "name": role_name, "cluster": mark["cluster"], "waiting_for": "owner"}
        )
        return

    try:
        active = await holder.connector.count_role_connections(role_name)
    except Exception as e:
        error_msg = f"Failed to count connections of read-only role '{role_name}': {e}"
        logger.exception(error_msg)
        results["errors"].append(error_msg)
        await record_mark_outcome(mark, "refused", cause="error")
        return
    if active > 0:
        msg = (
            f"Refusing to purge read-only role '{role_name}': "
            f"{active} active connection(s) - marked but in use, investigate before deleting"
        )
        logger.warning(msg)
        results.setdefault("refused", []).append({"type": "postgresql_user", "name": role_name, "reason": msg})
        await record_mark_outcome(mark, "refused", cause="active-connections")
        return

    await _purge_on_holder(servers, mark, _purge_postgres_user, service, results, dry_run, of_roles=True)


async def _purge_seaweedfs_resource(
    connector: SeaweedfsConnector,
    mark: dict,
    service: MarkedForDeletionService,
    results: dict[str, list],
    dry_run: bool,
) -> None:
    """Purge a SeaweedFS bucket, identity or policy that has passed the grace period.

    One function for the three types: they differ only in the command, and the connector
    already tolerates "does not exist", so a half-finished cleanup can be completed.
    """
    resource_type = mark["resource_type"]
    resource_name = mark["resource_name"]
    delete_resource = {
        "seaweedfs_policy": connector.delete_policy,
        "seaweedfs_user": connector.delete_user,
        "seaweedfs_bucket": connector.delete_bucket,
    }[resource_type]
    try:
        if dry_run:
            logger.info("[DRY RUN] Would purge %s: %s", resource_type, resource_name)
        else:
            await delete_resource(resource_name)
            await service.delete_mark(mark["id"])
            await record_mark_outcome(mark, "purged")
            logger.info("Purged %s: %s", resource_type, resource_name)
        results["purged"].append({"type": resource_type, "name": resource_name})
    except Exception as e:
        error_msg = f"Failed to purge {resource_type} '{resource_name}': {e}"
        logger.exception(error_msg)
        results["errors"].append(error_msg)
        await record_mark_outcome(mark, "refused", cause="error")


async def _purge_minio_bucket(
    connector: MinioConnector,
    alias: str,
    mark: dict,
    service: MarkedForDeletionService,
    results: dict[str, list],
    dry_run: bool,
) -> None:
    """Purge a MinIO bucket that has passed the grace period."""
    bucket_name = mark["resource_name"]
    try:
        if dry_run:
            logger.info("[DRY RUN] Would purge MinIO bucket: %s", bucket_name)
        else:
            await connector.delete_bucket(alias, bucket_name, force=True)
            await service.delete_mark(mark["id"])
            await record_mark_outcome(mark, "purged")
            logger.info("Purged MinIO bucket: %s", bucket_name)
        results["purged"].append({"type": "minio_bucket", "name": bucket_name})
    except Exception as e:
        error_msg = f"Failed to purge MinIO bucket '{bucket_name}': {e}"
        logger.exception(error_msg)
        results["errors"].append(error_msg)
        await record_mark_outcome(mark, "refused", cause="error")


async def _purge_minio_user(
    connector: MinioConnector,
    alias: str,
    mark: dict,
    service: MarkedForDeletionService,
    results: dict[str, list],
    dry_run: bool,
) -> None:
    """Purge a MinIO user that has passed the grace period."""
    username = mark["resource_name"]
    try:
        if dry_run:
            logger.info("[DRY RUN] Would purge MinIO user: %s", username)
        else:
            await connector.delete_user(alias, username)
            await service.delete_mark(mark["id"])
            await record_mark_outcome(mark, "purged")
            logger.info("Purged MinIO user: %s", username)
        results["purged"].append({"type": "minio_user", "name": username})
    except Exception as e:
        error_msg = f"Failed to purge MinIO user '{username}': {e}"
        logger.exception(error_msg)
        results["errors"].append(error_msg)
        await record_mark_outcome(mark, "refused", cause="error")


async def _purge_minio_policy(
    connector: MinioConnector,
    alias: str,
    mark: dict,
    service: MarkedForDeletionService,
    results: dict[str, list],
    dry_run: bool,
) -> None:
    """Purge a MinIO policy that has passed the grace period."""
    policy_name = mark["resource_name"]
    try:
        if dry_run:
            logger.info("[DRY RUN] Would purge MinIO policy: %s", policy_name)
        else:
            await connector.remove_policy(alias, policy_name)
            await service.delete_mark(mark["id"])
            await record_mark_outcome(mark, "purged")
            logger.info("Purged MinIO policy: %s", policy_name)
        results["purged"].append({"type": "minio_policy", "name": policy_name})
    except Exception as e:
        error_msg = f"Failed to purge MinIO policy '{policy_name}': {e}"
        logger.exception(error_msg)
        results["errors"].append(error_msg)
        await record_mark_outcome(mark, "refused", cause="error")


async def _purge_keycloak_client(
    mark: dict,
    service: MarkedForDeletionService,
    results: dict[str, list],
    dry_run: bool,
) -> None:
    """Purge a Keycloak client that was confirmed via the orphan sweep.

    The realm is stored in the mark metadata at confirm time. A client that
    is already gone counts as purged (the goal state is reached).
    """
    client_id = mark["resource_name"]
    metadata = mark.get("metadata", {})
    if isinstance(metadata, str):
        import json

        metadata = json.loads(metadata)
    realm = metadata.get("realm", "")

    if not realm:
        error_msg = f"Keycloak client mark '{client_id}' has no realm in metadata - cannot delete"
        logger.warning(error_msg)
        results["errors"].append(error_msg)
        await record_mark_outcome(mark, "refused", cause="error")
        return

    try:
        if dry_run:
            logger.info("[DRY RUN] Would purge Keycloak client: %s (realm %s)", client_id, realm)
            results["purged"].append({"type": "keycloak_client", "name": client_id, "realm": realm})
            return

        from opi.connectors.keycloak import create_keycloak_connector

        keycloak = await create_keycloak_connector(
            keycloak_url=settings.KEYCLOAK_URL,
            admin_username=settings.KEYCLOAK_ADMIN_USERNAME,
            admin_password=settings.KEYCLOAK_ADMIN_PASSWORD,
        )
        deleted = await keycloak.delete_client_by_client_id(realm, client_id)
        if not deleted:
            logger.info("Keycloak client '%s' already gone from realm '%s'", client_id, realm)
        await service.delete_mark(mark["id"])
        await record_mark_outcome(mark, "purged")
        results["purged"].append({"type": "keycloak_client", "name": client_id, "realm": realm})
    except Exception as e:
        error_msg = f"Failed to purge Keycloak client '{client_id}' in realm '{realm}': {e}"
        logger.exception(error_msg)
        results["errors"].append(error_msg)
        await record_mark_outcome(mark, "refused", cause="error")


#: The leftovers of a realm cleanup, in the order the summary names them.
_REALM_LEFTOVER_NAMES = {
    "keycloak_user_deletion": "admin",
    "keycloak_platform_client_deletion": "platform-client",
}


def _realm_purge_summary(mark: dict, realm: str, result: RealmCleanupResult) -> str | None:
    """The summary of a realm purge that only had leftovers left to remove, else None.

    A realm that disappeared earlier left its project admin in master and its platform
    client behind, and no report shows those: the sweep only looks at realms.
    """
    realm_absent = any(
        op["type"] == "keycloak_realm_deletion" and op["status"] == "not_found" for op in result.operations
    )
    leftovers = [
        _REALM_LEFTOVER_NAMES[op["type"]]
        for op in result.operations
        if op["type"] in _REALM_LEFTOVER_NAMES and op["status"] == "success"
    ]
    if not realm_absent or not leftovers:
        return None
    subject = subject_of(mark.get("project_name"), mark.get("deployment_name")) or "platform"
    return f"{subject}: realm {realm} was al weg, achtergebleven {' en '.join(leftovers)} verwijderd"


async def _purge_keycloak_realm(
    mark: dict,
    service: MarkedForDeletionService,
    results: dict[str, list],
    dry_run: bool,
) -> None:
    """Purge a Keycloak realm that was confirmed via the orphan sweep.

    Removes the realm, its admin in the master realm and its platform client, through the
    same function the project-deletion flow uses. Platform and system realms are refused
    here as well, so a mark on one of them can never take it down.
    """
    from opi.jobs.service_orphan_sweep import SKIPPED_REALMS, SYSTEM_REALMS

    realm = mark["resource_name"]
    project_name = mark["project_name"]
    cluster = mark["cluster"]

    if realm in SKIPPED_REALMS or realm in SYSTEM_REALMS or realm == settings.KEYCLOAK_DEFAULT_REALM:
        msg = f"Refusing to purge Keycloak realm '{realm}': platform or system realm"
        logger.warning(msg)
        results.setdefault("refused", []).append({"type": "keycloak_realm", "name": realm, "reason": msg})
        await record_mark_outcome(mark, "refused", cause="system-realm")
        return

    if dry_run:
        logger.info("[DRY RUN] Would purge Keycloak realm: %s (project %s)", realm, project_name)
        results["purged"].append({"type": "keycloak_realm", "name": realm})
        return

    from opi.manager.keycloak_manager import delete_project_realm_resources
    from opi.utils.naming import generate_project_admin_username

    result = await delete_project_realm_resources(
        project_name=project_name,
        cluster=cluster,
        realm_name=realm,
        admin_username=generate_project_admin_username(project_name, cluster),
        keycloak_host=settings.KEYCLOAK_URL,
    )
    results["errors"].extend(result.errors)
    if result.errors:
        await record_mark_outcome(mark, "refused", cause="error")
        return

    # A realm that is already gone reached the goal state, so the mark goes with it.
    await service.delete_mark(mark["id"])
    await record_mark_outcome(mark, "purged", summary=_realm_purge_summary(mark, realm, result))
    results["purged"].append({"type": "keycloak_realm", "name": realm})


async def _purge_backup_data(
    mark: dict,
    service: MarkedForDeletionService,
    results: dict[str, list],
    dry_run: bool,
) -> None:
    """Purge backup data (Kopia snapshots) for a deleted deployment.

    Lists all snapshots in the Kopia repository and deletes them individually.
    The Kopia connection details (bucket, prefix, password) are stored in the
    mark metadata at the time the resource was marked for deletion.
    """
    resource_name = mark["resource_name"]
    metadata = mark.get("metadata", {})
    if isinstance(metadata, str):
        import json

        metadata = json.loads(metadata)

    s3_bucket = metadata.get("s3_bucket")
    s3_prefix = metadata.get("s3_prefix")
    kopia_password = metadata.get("kopia_password")

    # S3 connection details are read from current settings rather than stored
    # in mark metadata, to avoid persisting credentials in the database.
    s3_endpoint = settings.BACKUP_S3_ENDPOINT
    s3_access_key = settings.BACKUP_S3_ACCESS_KEY
    s3_secret_key = settings.BACKUP_S3_SECRET_KEY
    s3_use_tls = settings.BACKUP_S3_USE_TLS

    if not all([s3_bucket, s3_prefix, s3_endpoint, kopia_password]):
        error_msg = (
            f"Incomplete backup metadata for '{resource_name}' - "
            "cannot connect to Kopia repository (manual cleanup required). "
            f"Mark '{mark['id']}' retained for visibility in admin API."
        )
        logger.warning(error_msg)
        results["errors"].append(error_msg)
        await record_mark_outcome(mark, "refused", cause="error")
        return

    if dry_run:
        logger.info("[DRY RUN] Would remove the offsite copy of '%s'", resource_name)
    elif not await remove_offsite_prefix(s3_prefix):
        error_msg = f"Failed to remove the offsite copy of '{resource_name}' - keeping mark for retry"
        logger.warning(error_msg)
        results["errors"].append(error_msg)
        await record_mark_outcome(mark, "refused", cause="error")
        return

    try:
        from opi.connectors.kopia import KopiaConnector, KopiaRepositoryConfig

        if not KopiaConnector.is_kopia_available:
            error_msg = f"Kopia CLI not available - cannot purge backup data for '{resource_name}'"
            logger.warning(error_msg)
            results["errors"].append(error_msg)
            await record_mark_outcome(mark, "refused", cause="error")
            return

        repo_config = KopiaRepositoryConfig(
            s3_endpoint=s3_endpoint,
            s3_bucket=s3_bucket,
            s3_access_key=s3_access_key,
            s3_secret_key=s3_secret_key,
            s3_prefix=s3_prefix,
            password=kopia_password,
            use_tls=s3_use_tls,
        )

        kopia = KopiaConnector()
        snapshots = await kopia.list_snapshots(repo_config)

        if not snapshots:
            logger.info("No snapshots found for '%s' - marking as purged", resource_name)
            if not dry_run:
                await service.delete_mark(mark["id"])
                await record_mark_outcome(mark, "purged")
            results["purged"].append({"type": "backup_data", "name": resource_name, "snapshots_deleted": 0})
            return

        if dry_run:
            logger.info(
                "[DRY RUN] Would purge %d backup snapshot(s) for '%s'",
                len(snapshots),
                resource_name,
            )
            results["purged"].append(
                {"type": "backup_data", "name": resource_name, "snapshots_deleted": len(snapshots)}
            )
            return

        deleted_count = 0
        for snapshot in snapshots:
            try:
                success = await kopia.delete_snapshot(repo_config, snapshot.snapshot_id)
                if success:
                    deleted_count += 1
                else:
                    logger.warning(
                        "Failed to delete snapshot %s for '%s'",
                        snapshot.snapshot_id,
                        resource_name,
                    )
            except (OSError, ValueError, KeyError, TypeError, KopiaConnectionError, KopiaExecutionError) as e:
                logger.warning(
                    "Error deleting snapshot %s for '%s': %s",
                    snapshot.snapshot_id,
                    resource_name,
                    e,
                )

        if deleted_count == len(snapshots):
            await service.delete_mark(mark["id"])
            await record_mark_outcome(mark, "purged")
            logger.info(
                "Purged all %d backup snapshot(s) for '%s'",
                deleted_count,
                resource_name,
            )
        else:
            logger.warning(
                "Only purged %d/%d backup snapshot(s) for '%s' - keeping mark for retry",
                deleted_count,
                len(snapshots),
                resource_name,
            )
        results["purged"].append({"type": "backup_data", "name": resource_name, "snapshots_deleted": deleted_count})

    except Exception as e:
        error_msg = f"Failed to purge backup data for '{resource_name}': {e}"
        logger.exception(error_msg)
        results["errors"].append(error_msg)
        await record_mark_outcome(mark, "refused", cause="error")


async def _purge_pvc(
    mark: dict,
    service: MarkedForDeletionService,
    results: dict[str, list],
    dry_run: bool,
) -> None:
    """Purge a PVC by removing its manifest from the deployment git repo.

    The manifest file was previously renamed with a ``.marked-for-deletion.yaml``
    suffix by ``PVCManager.handle_service_removal``.  This function:

    1. Checks out the deployment git repo via a ProjectManager.
    2. Deletes the marked manifest file.
    3. Regenerates ``kustomization.yaml`` so the file is no longer listed.
    4. Commits and pushes - ArgoCD will then prune the PVC.
    """
    resource_name = mark["resource_name"]
    project_name = mark["project_name"]
    metadata = mark.get("metadata", {})
    if isinstance(metadata, str):
        import json

        metadata = json.loads(metadata)

    deployment_path = metadata.get("deployment_path", "")
    deployment_name = mark.get("deployment_name", "")

    if not deployment_path:
        error_msg = (
            f"PVC mark '{resource_name}' for project '{project_name}' "
            "has no deployment_path in metadata - cannot locate manifest file"
        )
        logger.warning(error_msg)
        results["errors"].append(error_msg)
        await record_mark_outcome(mark, "refused", cause="error")
        return

    try:
        if dry_run:
            logger.info("[DRY RUN] Would purge PVC manifest: %s (project=%s)", resource_name, project_name)
            results["purged"].append({"type": "pvc", "name": resource_name})
            return

        from opi.manager.project_manager import ProjectManager

        project = get_project_store().get(project_name)
        if not project:
            error_msg = f"Project '{project_name}' not found - cannot purge PVC manifest '{resource_name}'"
            logger.warning(error_msg)
            results["errors"].append(error_msg)
            await record_mark_outcome(mark, "refused", cause="error")
            return

        async with ProjectManager(project_file_relative_path=f"projects/{project.filename}") as pm:
            project_data = await pm.get_contents()
            repositories = project_data.get("repositories", [])
            repo_config = repositories[0] if repositories else {}
            repo_name = repo_config.get("name", "") if isinstance(repo_config, dict) else ""

            workspace = await pm.get_deployment_workspace(repo_name, repo_config)

            async def _remove_marked_manifest() -> bool:
                """Remove the marked manifest and rebuild the kustomization."""
                full_output_dir = os.path.join(await workspace.get_working_dir(), deployment_path)
                manifest_path = os.path.join(full_output_dir, resource_name)
                if not os.path.exists(manifest_path):
                    logger.info("PVC manifest '%s' already removed from git - cleaning up mark", resource_name)
                    return False

                os.remove(manifest_path)
                logger.info("Deleted PVC manifest: %s", manifest_path)

                sops_files, regular_files = pm._manifest_generator.collect_manifest_files(
                    full_output_dir, include_subfolders=False
                )
                pm._manifest_generator.create_kustomization_files(
                    output_dir=full_output_dir,
                    sops_files=sops_files,
                    regular_files=regular_files,
                )
                logger.info("Regenerated kustomization.yaml for %s", deployment_path)
                return True

            removed = await workspace.mutate_and_push(
                f"Purge deferred PVC manifest {resource_name} for {project_name}/{deployment_name}",
                _remove_marked_manifest,
            )

            await service.delete_mark(mark["id"])
            await record_mark_outcome(mark, "purged")
            if removed:
                logger.info("Purged PVC manifest: %s (project=%s)", resource_name, project_name)

        results["purged"].append({"type": "pvc", "name": resource_name})

    except Exception as e:
        error_msg = f"Failed to purge PVC manifest '{resource_name}': {e}"
        logger.exception(error_msg)
        results["errors"].append(error_msg)
        await record_mark_outcome(mark, "refused", cause="error")


async def _purge_deployment_manifests(
    mark: dict,
    service: MarkedForDeletionService,
    results: dict[str, list],
    dry_run: bool,
) -> None:
    """Purge deployment manifests that were deferred because ArgoCD app deletion timed out.

    Only deletes manifests if the ArgoCD application is confirmed gone.
    If the app still exists, the mark is kept for the next reconciliation run.
    """
    resource_name = mark["resource_name"]
    project_name = mark["project_name"]
    deployment_name = mark["deployment_name"]
    cluster = mark["cluster"]
    metadata = mark.get("metadata", {})
    if isinstance(metadata, str):
        import json

        metadata = json.loads(metadata)

    repository_name = metadata.get("repository_name", "")
    argocd_app_name = metadata.get("argocd_app_name", "")

    try:
        from opi.connectors import create_argo_connector

        argo_connector = create_argo_connector()
        try:
            app_exists = await argo_connector.application_exists(argocd_app_name)
        except PermissionError:
            app_exists = False  # AppProject gone = app gone

        if app_exists:
            logger.info(
                "ArgoCD application '%s' still exists - keeping manifests for '%s' (will retry next run)",
                argocd_app_name,
                resource_name,
            )
            return

        logger.info(
            "ArgoCD application '%s' is gone - proceeding with manifest cleanup for '%s'",
            argocd_app_name,
            resource_name,
        )

        if dry_run:
            logger.info("[DRY RUN] Would purge deployment manifests: %s", resource_name)
            results["purged"].append({"type": "deployment_manifests", "name": resource_name})
            return

        from opi.manager.project_manager import ProjectManager
        from opi.utils.naming import generate_deployment_manifest_path

        project = get_project_store().get(project_name)
        if not project:
            logger.warning(
                "Project '%s' not found - cannot clean up manifests for '%s'. Removing mark.",
                project_name,
                resource_name,
            )
            await service.delete_mark(mark["id"])
            await record_mark_outcome(mark, "purged")
            results["purged"].append({"type": "deployment_manifests", "name": resource_name})
            return

        async with ProjectManager(project_file_relative_path=f"projects/{project.filename}") as pm:
            project_data = await pm.get_contents()
            repositories = project_data.get("repositories", [])
            repo_config = None
            for repo in repositories:
                if repo.get("name") == repository_name:
                    repo_config = repo
                    break

            if not repo_config:
                logger.warning(
                    "Repository '%s' not found in project '%s' - cannot clean up manifests. Removing mark.",
                    repository_name,
                    project_name,
                )
                await service.delete_mark(mark["id"])
                await record_mark_outcome(mark, "purged")
                results["purged"].append({"type": "deployment_manifests", "name": resource_name})
                return

            workspace = await pm.get_deployment_workspace(repository_name, repo_config)
            repo_path = repo_config.get("path", "")
            deployment_folder_path = generate_deployment_manifest_path(
                cluster, project_name, deployment_name, repo_path
            )

            async def _remove_deployment_folder() -> bool:
                folder_full_path = os.path.join(await workspace.get_working_dir(), deployment_folder_path)
                if not os.path.exists(folder_full_path):
                    return False
                await asyncio.to_thread(shutil.rmtree, folder_full_path)
                return True

            removed = await workspace.mutate_and_push(
                f"Deferred cleanup: delete deployment '{deployment_name}' manifests from project '{project_name}'",
                _remove_deployment_folder,
            )
            if removed:
                logger.info("Purged deployment manifests: %s", deployment_folder_path)
            else:
                logger.info("Deployment manifests already removed: %s", deployment_folder_path)

        await service.delete_mark(mark["id"])
        await record_mark_outcome(mark, "purged")
        results["purged"].append({"type": "deployment_manifests", "name": resource_name})

    except Exception as e:
        error_msg = f"Failed to purge deployment manifests '{resource_name}': {e}"
        logger.exception(error_msg)
        results["errors"].append(error_msg)
        await record_mark_outcome(mark, "refused", cause="error")


async def _purge_argocd_application(
    mark: dict,
    service: MarkedForDeletionService,
    results: dict[str, list],
    dry_run: bool,
) -> None:
    """Purge a confirmed orphan Application by taking its file out of the GitOps repo.

    Only the git file, exactly as the deployment removal does it: ArgoCD prunes the
    Application itself once the app-of-apps re-resolves HEAD. Its AppProject follows in the
    same commit when no Application in the folder names it any more.
    """
    resource_name = mark["resource_name"]
    project_name = mark["project_name"]
    cluster = mark["cluster"]

    if dry_run:
        logger.info("[DRY RUN] Would purge ArgoCD application '%s' of project '%s'", resource_name, project_name)
        results["purged"].append({"type": "argocd_application", "name": resource_name})
        return

    project = get_project_store().get(project_name)
    if not project:
        error_msg = f"Project '{project_name}' not found - cannot purge ArgoCD application '{resource_name}'"
        logger.warning(error_msg)
        results["errors"].append(error_msg)
        await record_mark_outcome(mark, "refused", cause="error")
        return

    try:
        from opi.connectors import create_argo_connector
        from opi.core.cluster_config import get_argo_namespace
        from opi.manager.project.argocd_files import application_files, remove_appproject_file_by_name
        from opi.manager.project_manager import ProjectManager

        async with ProjectManager(project_file_relative_path=f"projects/{project.filename}") as pm:
            workspace = await pm.get_argo_workspace()
            project_dir = os.path.join(await workspace.get_working_dir(), cluster, project_name)

            async def _remove_application() -> bool:
                applications, _unreadable = application_files(project_dir)
                ours = [(path, appproject) for path, name, appproject in applications if name == resource_name]
                if not ours:
                    logger.info("ArgoCD application '%s' is already out of git - cleaning up mark", resource_name)
                    return False
                for path, _appproject in ours:
                    os.remove(path)
                    logger.info("Deleted ArgoCD application file: %s", os.path.basename(path))
                for appproject in {appproject for _path, appproject in ours if appproject}:
                    remove_appproject_file_by_name(project_dir, appproject)
                pm._manifest_generator.create_kustomization_files(
                    output_dir=project_dir, namespace=get_argo_namespace(cluster)
                )
                return True

            removed = await workspace.mutate_and_push(
                f"Purge orphaned ArgoCD application '{resource_name}' of project '{project_name}'",
                _remove_application,
            )
            if removed:
                # Hard: this follows our own commit, so HEAD has to be resolved again instead
                # of read from the revision cache of the repo-server.
                await create_argo_connector().refresh_application("user-applications", hard_refresh=True)

        await service.delete_mark(mark["id"])
        await record_mark_outcome(mark, "purged")
        results["purged"].append({"type": "argocd_application", "name": resource_name})

    except Exception as e:
        error_msg = f"Failed to purge ArgoCD application '{resource_name}': {e}"
        logger.exception(error_msg)
        results["errors"].append(error_msg)
        await record_mark_outcome(mark, "refused", cause="error")


async def _purge_namespace(
    mark: dict,
    service: MarkedForDeletionService,
    results: dict[str, list],
    dry_run: bool,
) -> None:
    """Purge a namespace, but only when all safety conditions are met.

    Conditions:
    1. All PVCs marked for deletion in this namespace have been purged.
    2. No other marks reference this namespace (all resources cleaned up).
    """
    namespace = mark["resource_name"]
    cluster = mark["cluster"]

    try:
        ns_marks = await service.get_marks_in_namespace(namespace, cluster)
        other_marks = [m for m in ns_marks if m["id"] != mark["id"]]

        if other_marks:
            logger.info(
                "Skipping namespace '%s' purge - %d resource(s) still marked in this namespace",
                namespace,
                len(other_marks),
            )
            return

        if dry_run:
            logger.info("[DRY RUN] Would purge namespace: %s", namespace)
        else:
            # Import here to avoid circular imports
            from opi.connectors.kubectl import KubectlConnector

            kubectl = KubectlConnector()
            deleted = await kubectl.delete_namespace(namespace)
            if deleted:
                await service.delete_mark(mark["id"])
                logger.info("Purged namespace: %s", namespace)
            else:
                logger.info("Namespace '%s' was not found (already deleted)", namespace)
                await service.delete_mark(mark["id"])
            await record_mark_outcome(mark, "purged")

        results["purged"].append({"type": "namespace", "name": namespace})

    except Exception as e:
        error_msg = f"Failed to purge namespace '{namespace}': {e}"
        logger.exception(error_msg)
        results["errors"].append(error_msg)
        await record_mark_outcome(mark, "refused", cause="error")
