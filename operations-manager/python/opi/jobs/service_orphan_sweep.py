"""Report-first sweep for orphaned service resources.

Inventories actual service resources (PostgreSQL databases/users, Keycloak
clients, MinIO buckets, mail accounts) and classifies them against the expected set
derived from all project YAML files - the same truth source the delete API uses.

This sweep NEVER mutates anything. It produces a report; deletion happens
only via the confirm endpoint, which marks confirmed orphans for the normal
grace-period purge in ``opi.jobs.reconciliation``.

Classifications:
- ``expected``        - resource belongs to a live deployment
- ``system``          - platform infrastructure (system databases, built-in
                        Keycloak clients, backup buckets); never touched
- ``orphan_candidate``- matches our naming for a project resource, but no
                        live deployment claims it; eligible for confirmation
- ``in_use_anomaly``  - looks orphaned but shows signs of active use
                        (e.g. open database connections); NEVER confirmable,
                        needs human investigation (the waggl-9et scenario)
- ``unknown``         - does not match our naming conventions; never touched
"""

import logging
from datetime import UTC, datetime
from typing import Any

from opi.connectors.git_repo import argo_repo_config, credentials_from_repo_config, get_git_repo
from opi.connectors.keycloak import create_keycloak_connector
from opi.connectors.mail import MailRelayNotConfiguredError, create_mail_connector
from opi.connectors.minio_mc import create_minio_connector
from opi.core.config import settings
from opi.jobs.shared_postgres import SharedPostgresServer, SharedPostgresServers, shared_postgres_servers
from opi.services.expected_resources import build_expected_resources
from opi.services.marked_for_deletion_service import MarkedForDeletionService
from opi.utils.naming import (
    MAIL_PROJECT_ACCOUNT_PREFIX,
    _sanitize_for_identifier,
    _sanitize_for_lowercase,
    generate_argocd_application_filename,
    generate_argocd_project_application_name,
    generate_deployment_mail_account_name,
    generate_infrastructure_argocd_folder_path,
    generate_keycloak_client_id,
    generate_mail_account_name,
    generate_project_platform_client_id,
    generate_project_realm_name,
    get_output_filename_from_template,
)
from opi.utils.project_names import validate_project_name

logger = logging.getLogger(__name__)

#: The folder the bootstrap places beside the projects in the argo-applications repo; the
#: source and the reason are in bootstrap/argo-user-applications/_bootstrap/.
BOOTSTRAP_FOLDER = "_bootstrap"

#: How every writer of an Application file names it, so its Application name is the rest.
APPLICATION_FILE_SUFFIX = f"-{get_output_filename_from_template('argocd-application.yaml.jinja')}"

SYSTEM_DATABASES = {"postgres", "template0", "template1", "keycloak", "operations_manager", "forgejo"}
BUILTIN_KEYCLOAK_CLIENTS = {
    "account",
    "account-console",
    "admin-cli",
    "broker",
    "realm-management",
    "security-admin-console",
}
SYSTEM_KEYCLOAK_CLIENTS = {"operations-manager-invites"}
SKIPPED_REALMS = {"master"}
# Platform-owned realms that exist without a project file (e.g. OPI's own SSO
# realm). Classified as system; their clients are never enumerated.
SYSTEM_REALMS = {"operations-manager"}

# Classifications that may be confirmed for deletion. Everything else is
# untouchable by design.
CONFIRMABLE = "orphan_candidate"

#: What readonly_role_name appends; the sweep walks role names backwards to the owner.
READONLY_ROLE_SUFFIX = "_ro"


def _live_deployments(project_yamls: list[dict[str, Any]], cluster: str) -> dict[str, list[str]]:
    """Map project name -> deployment names on the given cluster."""
    result: dict[str, list[str]] = {}
    for project in project_yamls:
        name = project.get("name", "")
        deployments = [
            d.get("name", "") for d in project.get("deployments", []) if d.get("cluster") == cluster and d.get("name")
        ]
        if name:
            result[name] = deployments
    return result


def _classify_database(
    db_name: str,
    cluster: str,
    expected: dict[str, set[tuple[str, str]]],
    projects: dict[str, list[str]],
) -> tuple[str, str]:
    """Classify a database name. Returns (classification, reason)."""
    if db_name in SYSTEM_DATABASES or db_name.startswith("cnpg_"):
        return "system", "platform database"
    if (db_name, cluster) in expected["postgresql_database"]:
        return "expected", "belongs to a live deployment"

    for project_name in projects:
        prefix = _sanitize_for_identifier(project_name)
        if db_name == prefix or db_name.startswith(f"{prefix}_"):
            return (
                "orphan_candidate",
                f"matches project '{project_name}' naming but no live deployment claims it",
            )
    return "unknown", "does not match any project naming convention"


def _classify_readonly_role(
    role_name: str,
    cluster: str,
    expected: dict[str, set[tuple[str, str]]],
    server: SharedPostgresServer,
) -> tuple[str, str]:
    """Classify a ``_ro`` role against its owner. Returns (classification, reason).

    The suffix alone proves nothing: a deployment named ``x-ro`` has the ordinary user
    ``<project>_x_ro``, which is why the expected set is consulted first.
    """
    if (role_name, cluster) in expected["postgresql_user"]:
        return "expected", "belongs to a live deployment"
    owner = role_name.removesuffix(READONLY_ROLE_SUFFIX)
    if owner in (server.roles or set()):
        return "expected", f"read-only companion of existing role '{owner}'"
    if any(db_owner == role_name for db_owner in (server.database_owners or {}).values()):
        return "unknown", "owns a database, so not a read-only companion role"
    return CONFIRMABLE, f"read-only companion role whose owner '{owner}' no longer exists"


def _classify_project_realm_client(
    client_id: str,
    project_name: str,
    live_deployment_names: list[str],
) -> tuple[str, str]:
    """Classify a client inside a project realm."""
    if client_id in BUILTIN_KEYCLOAK_CLIENTS:
        return "system", "Keycloak built-in client"
    if client_id in SYSTEM_KEYCLOAK_CLIENTS:
        return "system", "platform-managed client"

    expected_ids: set[str] = set()
    for dep in live_deployment_names:
        base = generate_keycloak_client_id(project_name, dep)
        expected_ids.add(base)
        expected_ids.add(f"{base}-public")
    if client_id in expected_ids:
        return "expected", "belongs to a live deployment"

    project_prefix = _sanitize_for_lowercase(project_name)
    if client_id.startswith(f"{project_prefix}-"):
        return (
            "orphan_candidate",
            f"matches project '{project_name}' naming but no live deployment claims it",
        )
    return "unknown", "does not match project deployment naming"


def _realm_project_name(realm: str, cluster: str) -> str:
    """The project name a realm name encodes, or "" when the realm is not shaped like one.

    A project realm is ``{project}-{cluster}``, so the suffix has to be there and a name a
    project could actually carry has to stand in front of it. Compared through the generator,
    so the two cannot drift.

    The name rule is not cosmetic: the purge derives the master-realm admin with
    ``_sanitize_for_identifier`` (hyphen to underscore) while the realm keeps its hyphens, so
    an unvalidated ``a_b`` decoded out of a hand-made realm resolves to the admin account of
    live project ``a-b``.
    """
    suffix = f"-{_sanitize_for_lowercase(cluster)}"
    if not realm.endswith(suffix):
        return ""
    project = realm[: -len(suffix)]
    if not validate_project_name(project) or generate_project_realm_name(project, cluster) != realm:
        return ""
    return project


def _classify_mail_account(account: str, projects: dict[str, list[str]]) -> tuple[str, str]:
    """Classify an SMTP account on the relay. Returns (classification, reason).

    The relay has ONE flat account namespace, so the platform's own accounts stand next to
    the project accounts; they are classified as system and never confirmable. Everything
    without the project prefix is unknown rather than orphaned -- an account an
    administrator made by hand is not ours to propose for deletion.

    Since RC-401 an account belongs to a DEPLOYMENT, so the expected set is one name per
    live deployment. The one-per-project account of before it is an orphan candidate the
    moment no deployment is using it any more, which is also the backstop under the
    cleanup in ``MailManager._remove_legacy_project_account``.
    """
    if account in (settings.MAIL_PLATFORM_ACCOUNT, settings.MAIL_KEYCLOAK_ACCOUNT):
        return "system", "platform mail account"
    if not account.startswith(MAIL_PROJECT_ACCOUNT_PREFIX):
        return "unknown", "does not match the project account naming convention"

    for project_name, deployments in projects.items():
        if account in {generate_deployment_mail_account_name(project_name, dep) for dep in deployments}:
            return "expected", "belongs to a live deployment"
    for project_name in projects:
        if account == generate_mail_account_name(project_name):
            return (
                "orphan_candidate",
                f"the pre-RC-401 project account of '{project_name}'; every deployment has its own now",
            )
    return "orphan_candidate", "project account naming but no live deployment claims it"


def _classify_argocd_applications(
    tree: list[str], cluster: str, projects: dict[str, list[str]]
) -> list[dict[str, Any]]:
    """Classify the Application files in the project folders of the argo-applications repo.

    Expected are one Application per live deployment on this cluster, plus the project
    application of a project that has at least one. Folders of unknown projects, the
    infrastructure folders and the bootstrap folder stay with ``gitops_folders``: there the
    whole folder is the subject, not a file in it.
    """
    entries: list[dict[str, Any]] = []
    for path in sorted(tree):
        parts = path.split("/")
        if len(parts) != 3 or not parts[2].endswith(APPLICATION_FILE_SUFFIX):
            continue
        project_name, filename = parts[1], parts[2]
        if project_name not in projects:
            continue

        deployments = projects[project_name]
        expected_files = {generate_argocd_application_filename(project_name, name) for name in deployments}
        if deployments:
            expected_files.add(
                get_output_filename_from_template(
                    "argocd-application.yaml.jinja", generate_argocd_project_application_name(project_name)
                )
            )
        if filename in expected_files:
            classification, reason = "expected", "belongs to a live deployment of this project"
        else:
            classification, reason = (
                CONFIRMABLE,
                f"no live deployment of '{project_name}' on this cluster claims this Application; "
                "it keeps its AppProject in the folder and points at a namespace that is gone",
            )
        entries.append(
            {
                "name": filename.removesuffix(APPLICATION_FILE_SUFFIX),
                "project": project_name,
                "path": f"{cluster}/{project_name}/{filename}",
                "classification": classification,
                "reason": reason,
            }
        )
    return entries


async def sweep(
    project_yamls: list[dict[str, Any]],
    cluster: str,
    keycloak_url: str | None = None,
) -> dict[str, Any]:
    """Run the read-only orphan sweep and return a structured report.

    Each inventory section is independent: a connector failure degrades the
    report (recorded in ``errors``) instead of failing the whole sweep.
    """
    expected = build_expected_resources(project_yamls)
    projects = _live_deployments(project_yamls, cluster)

    report: dict[str, Any] = {
        "cluster": cluster,
        "generated_at": datetime.now(tz=UTC).isoformat(),
        "databases": [],
        "postgresql_roles": [],
        "keycloak_realms": [],
        "keycloak_clients": [],
        "minio_buckets": [],
        "mail_accounts": [],
        "gitops_folders": [],
        "argocd_applications": [],
        "stale_marks": [],
        "errors": [],
    }

    actual_databases: set[str] = set()
    actual_roles: set[str] = set()

    # PostgreSQL databases, on every shared server: a project on PostgreSQL 18 has its
    # database on the other cluster, and reading only the default one would report every
    # 18 database as absent. A server that does not answer degrades the report (its error is
    # recorded) instead of failing the sweep.
    try:
        servers = shared_postgres_servers()
        await servers.load_inventory()
    except Exception as e:
        logger.exception("Orphan sweep: database inventory failed")
        report["errors"].append(f"database inventory failed: {e}")
        servers = SharedPostgresServers()
    report["errors"].extend(f"database inventory failed: {error}" for error in servers.errors)
    for server in servers.servers:
        for db_name in sorted(server.databases or ()):
            actual_databases.add(db_name)
            classification, reason = _classify_database(db_name, cluster, expected, projects)
            entry: dict[str, Any] = {
                "name": db_name,
                "classification": classification,
                "reason": reason,
                "postgres_version": server.version,
            }
            if classification == CONFIRMABLE:
                # Liveness gate: an orphan candidate with open connections is
                # an anomaly, not a candidate.
                try:
                    active = await server.connector.count_active_connections(db_name)
                except Exception as e:
                    # Fails closed: a candidate whose liveness could not be measured is not a
                    # candidate, or the confirm endpoint would hand it to the purge unmeasured.
                    logger.exception(f"Orphan sweep: connection count failed for '{db_name}'")
                    report["errors"].append(f"connection count for '{db_name}' failed: {e}")
                    entry["classification"] = "in_use_anomaly"
                    entry["reason"] = f"{reason}; LIVENESS UNKNOWN ({e}) - investigate, do not delete"
                    report["databases"].append(entry)
                    continue
                if active > 0:
                    entry["classification"] = "in_use_anomaly"
                    entry["reason"] = f"{reason}; HAS {active} ACTIVE CONNECTION(S) - investigate, do not delete"
                entry["active_connections"] = active
            report["databases"].append(entry)

    # The read-only companion roles. A role is only a candidate when nothing claims it: not
    # the expected set, not an existing owner, not a database it owns, and no open session.
    for server in servers.servers:
        actual_roles.update(server.roles or ())
        for role_name in sorted(role for role in (server.roles or ()) if role.endswith(READONLY_ROLE_SUFFIX)):
            classification, reason = _classify_readonly_role(role_name, cluster, expected, server)
            role_entry: dict[str, Any] = {
                "name": role_name,
                "classification": classification,
                "reason": reason,
                "readonly_of": role_name.removesuffix(READONLY_ROLE_SUFFIX),
                "postgres_version": server.version,
            }
            if classification == CONFIRMABLE:
                try:
                    active = await server.connector.count_role_connections(role_name)
                except Exception as e:
                    logger.exception(f"Orphan sweep: connection count failed for role '{role_name}'")
                    report["errors"].append(f"connection count for role '{role_name}' failed: {e}")
                    role_entry["classification"] = "in_use_anomaly"
                    role_entry["reason"] = f"{reason}; LIVENESS UNKNOWN ({e}) - investigate, do not delete"
                    report["postgresql_roles"].append(role_entry)
                    continue
                if active > 0:
                    role_entry["classification"] = "in_use_anomaly"
                    role_entry["reason"] = f"{reason}; HAS {active} ACTIVE CONNECTION(S) - investigate, do not delete"
                role_entry["active_connections"] = active
            report["postgresql_roles"].append(role_entry)

    # Keycloak realms and clients
    try:
        url = keycloak_url or settings.KEYCLOAK_URL
        keycloak = await create_keycloak_connector(
            keycloak_url=url,
            admin_username=settings.KEYCLOAK_ADMIN_USERNAME,
            admin_password=settings.KEYCLOAK_ADMIN_PASSWORD,
        )

        realm_to_project = {generate_project_realm_name(p, cluster): p for p in projects}
        platform_realm = settings.KEYCLOAK_DEFAULT_REALM
        expected_platform_clients = {generate_project_platform_client_id(p, cluster) for p in projects}
        # Platform clients of system realms (e.g. OPI's own) are infrastructure.
        system_platform_clients = {generate_project_platform_client_id(r, cluster) for r in SYSTEM_REALMS}

        for realm in await keycloak.list_realms():
            if realm in SKIPPED_REALMS:
                continue

            if realm in SYSTEM_REALMS:
                report["keycloak_realms"].append(
                    {"name": realm, "classification": "system", "reason": "platform-owned realm"}
                )
                continue

            if realm == platform_realm:
                report["keycloak_realms"].append(
                    {"name": realm, "classification": "system", "reason": "platform realm"}
                )
                for client in await keycloak.list_clients(realm):
                    cid = client["client_id"]
                    if (
                        cid in BUILTIN_KEYCLOAK_CLIENTS
                        or cid in SYSTEM_KEYCLOAK_CLIENTS
                        or cid in system_platform_clients
                    ):
                        classification, reason = "system", "Keycloak built-in or platform client"
                    elif cid in expected_platform_clients:
                        classification, reason = "expected", "platform client of a live project"
                    elif cid.endswith(f"-{cluster}-platform"):
                        classification, reason = (
                            "orphan_candidate",
                            "platform client naming but no live project claims it",
                        )
                    else:
                        classification, reason = "unknown", "not a platform client pattern"
                    report["keycloak_clients"].append(
                        {
                            "realm": realm,
                            "client_id": cid,
                            "public": client["public"],
                            "classification": classification,
                            "reason": reason,
                        }
                    )
                continue

            project_name = realm_to_project.get(realm)
            if project_name is None:
                # Only a realm whose name is {project}-{cluster} is ours to propose for
                # deletion; a hand-made realm without that shape is nobody's orphan.
                orphan_project = _realm_project_name(realm, cluster)
                if orphan_project:
                    report["keycloak_realms"].append(
                        {
                            "name": realm,
                            "project": orphan_project,
                            "classification": CONFIRMABLE,
                            "reason": f"project realm naming but no live project '{orphan_project}' claims it",
                        }
                    )
                else:
                    report["keycloak_realms"].append(
                        {
                            "name": realm,
                            "classification": "unknown",
                            "reason": "does not match the project realm naming convention",
                        }
                    )
                continue

            report["keycloak_realms"].append(
                {"name": realm, "classification": "expected", "reason": f"realm of live project '{project_name}'"}
            )
            for client in await keycloak.list_clients(realm):
                classification, reason = _classify_project_realm_client(
                    client["client_id"], project_name, projects.get(project_name, [])
                )
                report["keycloak_clients"].append(
                    {
                        "realm": realm,
                        "client_id": client["client_id"],
                        "public": client["public"],
                        "classification": classification,
                        "reason": reason,
                    }
                )
    except Exception as e:
        logger.exception("Orphan sweep: Keycloak inventory failed")
        report["errors"].append(f"keycloak inventory failed: {e}")

    # MinIO buckets
    try:
        from opi.core.cluster_config import get_minio_host, get_minio_port

        minio = create_minio_connector()
        alias = "orphan-sweep"
        await minio.configure_alias(
            alias,
            f"{get_minio_host(cluster)}:{get_minio_port(cluster)}",
            settings.MINIO_ADMIN_ACCESS_KEY,
            settings.MINIO_ADMIN_SECRET_KEY,
            secure=settings.MINIO_USE_TLS,
        )

        for bucket in await minio.list_buckets(alias):
            bucket_name = bucket.get("name", "") if isinstance(bucket, dict) else str(bucket)
            if not bucket_name:
                continue
            if bucket_name.startswith("backup-"):
                classification, reason = "system", "backup destination bucket"
            elif (bucket_name, cluster) in expected["minio_bucket"]:
                classification, reason = "expected", "belongs to a live deployment"
            else:
                classification, reason = "unknown", "does not match any project naming convention"
                for project_name in projects:
                    prefix = _sanitize_for_lowercase(project_name)
                    if bucket_name == prefix or bucket_name.startswith(f"{prefix}-"):
                        classification = "orphan_candidate"
                        reason = f"matches project '{project_name}' naming but no live deployment claims it"
                        break
            report["minio_buckets"].append({"name": bucket_name, "classification": classification, "reason": reason})
    except Exception as e:
        logger.exception("Orphan sweep: MinIO inventory failed")
        report["errors"].append(f"minio inventory failed: {e}")

    # Mail accounts on the relay. The project file carries no account data, so what the
    # relay holds can only be weighed against the EXPECTED names. A failed inventory is
    # reported as an error and not as an empty list: empty would make every account look
    # like an orphan.
    try:
        mail = await create_mail_connector()
        for account in await mail.list_principals():
            classification, reason = _classify_mail_account(account, projects)
            report["mail_accounts"].append({"name": account, "classification": classification, "reason": reason})
    except MailRelayNotConfiguredError:
        logger.info("Orphan sweep: geen mailrelay op dit cluster, geen mailaccounts te inventariseren")
    except Exception as e:
        logger.exception("Orphan sweep: mail inventory failed")
        report["errors"].append(f"mail inventory failed: {e}")

    # ArgoCD GitOps folders. A folder here is an orphan as soon as no project of that name
    # exists: both sides come from the same source. A left-behind folder cannot be removed
    # with kubectl, because the app-of-apps puts its Application straight back and that one
    # fails on "app path does not exist" every 30 seconds.
    try:
        config = argo_repo_config()
        repo = get_git_repo(config["url"], config["branch"])
        credentials = credentials_from_repo_config(config)
        # This sweep decides on removals, so it must not read a stale state.
        tip = await repo.sync(credentials)

        known_projects = {p.get("name") for p in project_yamls if p.get("name")}
        # Named by the same helper that writes them, so the two cannot drift apart.
        infrastructure_folders = {
            generate_infrastructure_argocd_folder_path(cluster, str(name)).rsplit("/", 1)[-1] for name in known_projects
        }
        tree = await repo.list_tree(cluster, tip)
        # A project folder only exists when something is in it: {cluster}/{project}/<file>.
        folders = {parts[1] for path in tree if len(parts := path.split("/")) > 2}
        for folder_name in sorted(folders):
            if folder_name in known_projects:
                classification, reason = "expected", "belongs to an existing project"
            elif folder_name in infrastructure_folders:
                classification, reason = "expected", "the infrastructure of an existing project"
            elif folder_name == BOOTSTRAP_FOLDER:
                classification, reason = (
                    "expected",
                    "placed by the bootstrap, keeps user-applications from rendering empty",
                )
            else:
                classification, reason = (
                    CONFIRMABLE,
                    "no project with this name exists; the root application keeps recreating "
                    "an Application that fails on 'app path does not exist'",
                )
            report["gitops_folders"].append(
                {
                    "path": f"{cluster}/{folder_name}",
                    "project": folder_name,
                    "classification": classification,
                    "reason": reason,
                }
            )
        # The Applications inside the folder of an existing project.
        report["argocd_applications"].extend(_classify_argocd_applications(tree, cluster, projects))
    except Exception as e:
        logger.exception("Orphan sweep: GitOps folder inventory failed")
        report["errors"].append(f"gitops folder inventory failed: {e}")

    # Stale or wrong marks
    try:
        service = MarkedForDeletionService()
        for mark in await service.get_all_marks():
            rtype = mark["resource_type"]
            rname = mark["resource_name"]
            rcluster = mark["cluster"]
            if rtype in expected and (rname, rcluster) in expected[rtype]:
                report["stale_marks"].append(
                    {
                        "type": rtype,
                        "name": rname,
                        "cluster": rcluster,
                        "reason": "resource is in the expected set - mark is wrong, should be unmarked",
                    }
                )
            elif (rtype == "postgresql_database" and actual_databases and rname not in actual_databases) or (
                rtype == "postgresql_user" and actual_roles and rname not in actual_roles
            ):
                report["stale_marks"].append(
                    {
                        "type": rtype,
                        "name": rname,
                        "cluster": rcluster,
                        "reason": "resource no longer exists - mark is stale, purge would no-op",
                    }
                )
    except Exception as e:
        logger.exception("Orphan sweep: mark analysis failed")
        report["errors"].append(f"mark analysis failed: {e}")

    report["summary"] = _summarize(report)
    return report


def _summarize(report: dict[str, Any]) -> dict[str, int]:
    """Count classifications across all sections."""
    counts: dict[str, int] = {}
    for section in (
        "databases",
        "postgresql_roles",
        "keycloak_realms",
        "keycloak_clients",
        "minio_buckets",
        "mail_accounts",
        "argocd_applications",
    ):
        for entry in report[section]:
            key = entry["classification"]
            counts[key] = counts.get(key, 0) + 1
    counts["stale_marks"] = len(report["stale_marks"])
    return counts
