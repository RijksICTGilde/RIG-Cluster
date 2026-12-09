"""Manager for a project's own vault in OpenBao.

What OPI arranges is ACCESS and the two empty secrets a project writes its content in: the
policies per role, the identity group each role's members sit in, and the login role the
pods of each deployment use. It hands no value to anything (besluit 2 of the plan).

Two paths in this file do read a value: deleting a project, which exports the keys to the
backup destination before wiping them (besluit 8), and the one-off moves out of an earlier
layout (into the project's own namespace, and into the shared secret). Neither hands a value
to anything else.
"""

from __future__ import annotations

import json
import logging
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from opi.connectors.keycloak import KeycloakConnector, create_keycloak_connector
from opi.connectors.kubectl import KubectlConnector
from opi.connectors.minio_mc import MinioConnector
from opi.connectors.openbao import OpenBaoConnector, OpenBaoLogin, OpenBaoNotConfiguredError
from opi.core.cluster_config import get_prefixed_namespace
from opi.core.config import settings
from opi.generation.manifests import ManifestGenerator, render_template
from opi.manager.backup.base import get_backup_bucket_name
from opi.manager.bootstrap.keycloak_setup import extract_realm_from_discovery_url
from opi.services.catalog.vault.endpoint import vault_endpoint
from opi.services.catalog.vault.policies import (
    JWT_MOUNT,
    OIDC_MOUNT,
    OPERATIONS_MANAGER_ROLE,
    generate_pod_policy,
    generate_policy,
    group_name,
    human_roles,
    legacy_pod_policy_name,
    legacy_pod_role_name,
    pod_policy_name,
    pod_role_name,
    policy_name,
)
from opi.services.project_members import human_members_from_data
from opi.services.services_enums import ServiceType
from opi.utils.env_vars import UPPERCASE_ENV_VAR_NAME_PATTERN
from opi.utils.naming import SHARED_VAULT_SECRET_NAME, generate_project_service_account_name
from opi.utils.patterns import KUBERNETES_NAME_PATTERN

if TYPE_CHECKING:
    from opi.manager.project_manager import ProjectManager
    from opi.services.marked_for_deletion_service import MarkedForDeletionService

logger = logging.getLogger(__name__)

#: Where an export of a deleted project's vault lands in the backup bucket.
#:
#: Note what this does NOT get: the only lifecycle rule the platform puts on a backup bucket
#: covers noncurrent VERSIONS, and Kopia's retention covers Kopia snapshots. A plain object
#: under this prefix falls under neither, so it stays until somebody removes it. How long a
#: deleted project's secrets may live is an open decision; see features/vault.md.
EXPORT_PREFIX = "vault-export"

#: Alias the mc commands of this manager use for the backup destination.
_BACKUP_ALIAS = "vault-backup"

#: The Keycloak client OpenBao logs people in with, and the one the authorization wall in
#: front of its UI uses. Two clients, because they authenticate two different things: the
#: wall decides whether a request reaches OpenBao at all, OpenBao decides who you are in it.
OIDC_CLIENT_ID = "openbao"
WALL_CLIENT_ID = "openbao-wall"

#: The Secret the wall Deployment reads its client credentials from. Written by OPI, because
#: OPI creates the client and a copy in git would be a second place to keep in step.
WALL_SECRET_NAME = "openbao-wall-oidc"  # noqa: S105  # the name of a Secret, not a secret

#: Name of the wall Deployment, which the ConfigMap with its sign-in card is named after
#: (``<name>-oauth2-signin``, the way the template builds it). The manifest in
#: infrastructure/ mounts that ConfigMap, so this name and that manifest have to agree.
WALL_DEPLOYMENT_NAME = "openbao-wall"

#: The role a person's OIDC login lands on. Carries no policy of its own: the identity
#: groups do, so what someone may do follows from their roles in the project file.
OIDC_ROLE = "zad"

#: The role the login step exchanges the id token of the wall on. On the SAME auth mount as
#: the interactive login, so a member's entity alias (keyed on the mount accessor plus their
#: email) matches either way and both logins carry their group policies (measured on 2.7.2,
#: 09-12-2026). The login step's Deployment names this mount and this role in its
#: environment, so these two names and that manifest have to say the same thing.
WALL_ROLE = "zad-wall"

#: The entry an earlier release put in an empty project folder to make the folder exist. A
#: project's namespace holds its own kv engine, which exists while it is empty, so this one
#: is removed rather than moved.
FOLDER_MARKER_KEY = "LEESMIJ"

#: The field a key of the previous layout carried its value in. Read once, to move it into
#: the shared secret; see ``_migrate_legacy_keys``.
LEGACY_VALUE_FIELD = "value"


def vault_connector() -> OpenBaoConnector:
    """OPI's connection to the vault of the cluster it manages.

    Raises ``OpenBaoNotConfiguredError`` when the cluster has no OpenBao: policies that
    were never written leave a member without access, and they only find out when they try
    the UI. Logging in happens on the first call, with the projected service-account token
    of OPI's own pod.
    """
    endpoint = vault_endpoint(settings.CLUSTER_MANAGER)
    if endpoint is None:
        raise OpenBaoNotConfiguredError(f"cluster '{settings.CLUSTER_MANAGER}' heeft geen OpenBao")
    return OpenBaoConnector(
        endpoint.address,
        OpenBaoLogin(JWT_MOUNT, OPERATIONS_MANAGER_ROLE, settings.OPENBAO_TOKEN_FILE),
    )


class VaultManager:
    """Creates, updates and removes a project's access to its own vault."""

    def __init__(self, project_manager: ProjectManager) -> None:
        self.project_manager = project_manager
        #: Whether the mounts and the login of the vault itself have been arranged in this
        #: process. See ``_ensure_platform_setup``.
        self._platform_ready = False

    def _connector(self) -> OpenBaoConnector:
        return vault_connector()

    def _uses_vault(self, project_data: dict[str, Any]) -> bool:
        """Whether this project selected the vault service."""
        from opi.services.services import service_entry_name

        names = [service_entry_name(entry) for entry in project_data.get("services", []) or []]
        return ServiceType.VAULT.value in names

    async def create_resources_for_project(self, project_data: dict[str, Any]) -> dict[str, Any]:
        """Policies, groups and pod role. Idempotent. Groups replaced per file, so members
        who left or changed role are corrected. Not cached per project (would miss data changes);
        platform setup is cached (same for all projects).
        """
        project = str(project_data.get("name") or "")
        results: dict[str, Any] = {
            "service": ServiceType.VAULT.value,
            "project": project,
            "operations": [],
            "success": True,
            "errors": [],
        }
        if not project or not self._uses_vault(project_data):
            return results

        connector = self._connector()
        await self._ensure_platform_setup(connector)
        await connector.ensure_project_namespace(project)
        await self._ensure_human_access(connector, project_data, project, results)
        # Before the secrets go down: a write cannot update, so an empty secret of its own
        # would block the move of the one that still holds the team's keys.
        await self._migrate_to_namespace(connector, project, results)
        stale = await self._ensure_secrets(connector, project_data, results)
        await self._ensure_pod_access(connector, project_data, stale, results)
        return results

    async def _ensure_platform_setup(self, connector: OpenBaoConnector) -> None:
        """Fallback for the project path: the startup hook normally arranged this already
        (RC-556), and a project must never find the platform side missing.

        Cached per process: the setup is idempotent, but repeating it on every project
        costs a handful of Keycloak and OpenBao calls for nothing.
        """
        if self._platform_ready:
            return
        await ensure_platform_setup(connector)
        self._platform_ready = True

    async def _ensure_human_access(
        self,
        connector: OpenBaoConnector,
        project_data: dict[str, Any],
        project: str,
        results: dict[str, Any],
    ) -> None:
        """One policy and one group per role, with the project's members in them."""
        accessor = await connector.mount_accessor(OIDC_MOUNT)
        members_by_role = _members_by_role(project_data)
        # The entity of a person, kept across the roles of this run: someone with two roles
        # is one person in the vault, and asking twice would only cost a call.
        entities: dict[str, str] = {}
        for role in human_roles():
            await connector.write_policy(policy_name(project, role), generate_policy(project, role))
            entity_ids = []
            for email in sorted(members_by_role.get(role.value, set())):
                if email not in entities:
                    entity_id = await connector.ensure_entity(_entity_name(email))
                    await connector.ensure_entity_alias(entity_id, accessor, email)
                    entities[email] = entity_id
                entity_ids.append(entities[email])
            await connector.put_group(group_name(project, role), [policy_name(project, role)], entity_ids)
            results["operations"].append(f"vault: rol {role.value} met {len(entity_ids)} lid/leden")

    async def _ensure_pod_access(
        self,
        connector: OpenBaoConnector,
        project_data: dict[str, Any],
        stale: set[str],
        results: dict[str, Any],
    ) -> None:
        """One JWT role and one policy per deployment of this cluster.

        Per deployment and not per project: each role carries a policy that opens the shared
        secret and that deployment's own, so the token of one deployment reads no other's.
        The BINDING does not separate them, since every deployment of a project shares the
        namespace and the service account; the policy does, together with the fact that only
        the init container mounts a token with the ``openbao`` audience.
        """
        endpoint = vault_endpoint(settings.CLUSTER_MANAGER)
        if endpoint is None:
            raise OpenBaoNotConfiguredError(f"cluster '{settings.CLUSTER_MANAGER}' heeft geen OpenBao")
        project = str(project_data.get("name") or "")
        subjects = _pod_subjects(project_data)
        # The project-wide role of the previous release opened every deployment's secret, so
        # leaving it behind would keep the separation open.
        await connector.delete_jwt_role(JWT_MOUNT, legacy_pod_role_name(project))
        await connector.delete_policy(legacy_pod_policy_name(project))
        for deployment in sorted(stale):
            await connector.delete_jwt_role(JWT_MOUNT, pod_role_name(project, deployment))
            await connector.delete_policy(pod_policy_name(project, deployment))
        for deployment, subject in sorted(subjects.items()):
            await connector.write_policy(pod_policy_name(project, deployment), generate_pod_policy(project, deployment))
            await connector.put_jwt_role(
                JWT_MOUNT,
                pod_role_name(project, deployment),
                {
                    "role_type": "jwt",
                    "user_claim": "sub",
                    "bound_audiences": [settings.OPENBAO_TOKEN_AUDIENCE],
                    "bound_issuer": endpoint.token_issuer,
                    "bound_subject": "",
                    "bound_claims": {"sub": [subject]},
                    "token_policies": [pod_policy_name(project, deployment)],
                    "token_ttl": settings.OPENBAO_TOKEN_TTL,
                    "token_max_ttl": settings.OPENBAO_TOKEN_TTL,
                    "token_no_default_policy": True,
                },
            )
        results["operations"].append(f"vault: pod-role voor {len(subjects)} deployment(s)")

    # The shared signature of every manager's removal hook, which the generic dispatch
    # calls positionally; narrowing it here would break that one call site for everyone.
    async def handle_service_removal(  # noqa: PLR0913
        self,
        project_name: str,
        deployment_name: str,
        deployment_data: dict[str, Any] | None,
        project_data: dict[str, Any],
        marked_for_deletion_service: MarkedForDeletionService | None = None,
    ) -> dict[str, Any]:
        """Clean up when the vault is removed from a project.

        The vault belongs to the PROJECT, so removing it from one deployment is not a reason
        to take it away: as long as the project still has the service, the roles and the
        secrets are rewritten for the deployments that are left. Only a project that no
        longer has the service loses access entirely, and then the data goes too.
        """
        if self._uses_vault(project_data):
            result = await self.create_resources_for_project(project_data)
            result["trigger"] = "service_removal"
            return result
        result = await self.delete_resources_for_project(project_data)
        result["trigger"] = "service_removal"
        return result

    async def delete_resources_for_project(self, project_data: dict[str, Any]) -> dict[str, Any]:
        """Export the project's keys, then remove its data, policies, groups and roles.

        The export goes first and a failing export stops the wipe: the alternative is data
        gone with no copy of it, which is the one outcome nobody can repair.

        The entities stay: one entity is one person, shared with every other project they
        are in, and it carries no policy of its own.
        """
        project = str(project_data.get("name") or "")
        results: dict[str, Any] = {
            "service": ServiceType.VAULT.value,
            "project": project,
            "operations": [],
            "success": True,
            "errors": [],
        }
        if not project:
            return results

        try:
            connector = self._connector()
        except OpenBaoNotConfiguredError as error:
            results["operations"].append(f"vault: niets op te ruimen ({error})")
            return results

        exported = await self._export_keys(connector, project)
        results["operations"].append(f"vault: {exported} sleutel(s) geexporteerd naar de back-upbestemming")

        # The namespace takes its kv engine, its secrets and every version of them with it
        # (measured on 2.7.2, RC-562 A6). What stays in root is what OPI itself put there:
        # the policies, the groups and the login roles below.
        await connector.delete_project_namespace(project)
        for key in await connector.list_legacy_keys(project):
            await connector.delete_legacy_key(project, key)
        for role in human_roles():
            await connector.delete_group(group_name(project, role))
            await connector.delete_policy(policy_name(project, role))
        for deployment in sorted(_pod_subjects(project_data)):
            await connector.delete_jwt_role(JWT_MOUNT, pod_role_name(project, deployment))
            await connector.delete_policy(pod_policy_name(project, deployment))
        await connector.delete_jwt_role(JWT_MOUNT, legacy_pod_role_name(project))
        await connector.delete_policy(legacy_pod_policy_name(project))
        results["operations"].append("vault: data, policies, groepen en pod-roles verwijderd")
        return results

    async def _ensure_secrets(
        self,
        connector: OpenBaoConnector,
        project_data: dict[str, Any],
        results: dict[str, Any],
    ) -> set[str]:
        """Lay down the shared secret and one per deployment, and return the secrets that
        belong to a deployment this project no longer has.

        A secret that is already there is never touched: the write carries check-and-set on
        version 0, and OPI's policy grants ``create`` without ``update``.
        """
        project = str(project_data.get("name") or "")
        deployments = set(_pod_subjects(project_data))
        present = {key for key in await connector.list_keys(project) if "/" not in key}
        legacy = {key for key in present if re.match(UPPERCASE_ENV_VAR_NAME_PATTERN, key)}
        await self._migrate_legacy_keys(connector, project, legacy, results)
        created = 0
        for secret in [SHARED_VAULT_SECRET_NAME, *sorted(deployments)]:
            created += await connector.create_key_if_absent(project, secret, {})
        results["operations"].append(f"vault: {created} van {len(deployments) + 1} secret(s) aangemaakt")
        # Only names a deployment could carry: a member names a secret themselves, and the
        # caller turns these into a role and a policy to DELETE.
        stale = present - legacy - deployments - {SHARED_VAULT_SECRET_NAME}
        return {name for name in stale if re.match(KUBERNETES_NAME_PATTERN, name)}

    async def _migrate_to_namespace(
        self,
        connector: OpenBaoConnector,
        project: str,
        results: dict[str, Any],
    ) -> None:
        """Move the secrets of the layout before the namespaces, a prefix in root, into the
        project's own namespace. Once, and replay-safe.

        Writes first and removes the old one only once the new one is there, so a run that
        stops halfway loses nothing and simply runs again. A secret the namespace already
        holds cannot be written (OPI may create, not update), and then the old one STAYS:
        the step by hand for that is in docs/operations/openbao.md.
        """
        blocked = 0
        moved = 0
        for key in await connector.list_legacy_keys(project):
            if key == FOLDER_MARKER_KEY:
                await connector.delete_legacy_key(project, key)
                continue
            values = await connector.read_legacy_key(project, key)
            if values is None:
                continue
            if not await connector.create_key_if_absent(project, key, values):
                blocked += 1
                continue
            await connector.delete_legacy_key(project, key)
            moved += 1
        if moved:
            results["operations"].append(f"vault: {moved} secret(s) verplaatst naar de eigen namespace")
        if blocked:
            # The count, never the names: a log line is read by more people than the vault is.
            logger.warning(
                "Vault van project '%s': %d secret(s) staan nog in de oude opzet en bestaan al in de "
                "namespace; zie het draaiboek",
                project,
                blocked,
            )
            results["operations"].append(f"vault: {blocked} secret(s) niet verplaatst, zie het draaiboek")

    async def _migrate_legacy_keys(
        self,
        connector: OpenBaoConnector,
        project: str,
        legacy: set[str],
        results: dict[str, Any],
    ) -> None:
        """Move the keys of the previous layout (one secret per key, in a field ``value``)
        into the shared secret, once.

        Only when the shared secret is not there yet: OPI may create a secret but not update
        one, so the fields have to go in with the write that creates it. A folder that
        already has the shared secret keeps its old keys, and the step by hand for that is in
        docs/operations/openbao.md.
        """
        if not legacy:
            return
        values: dict[str, str] = {}
        for key in sorted(legacy):
            data = await connector.read_key(project, key) or {}
            if LEGACY_VALUE_FIELD in data:
                values[key] = str(data[LEGACY_VALUE_FIELD])
        if not values:
            return
        if not await connector.create_key_if_absent(project, SHARED_VAULT_SECRET_NAME, values):
            # The count, never the names: a log line is read by more people than the vault is.
            logger.warning(
                "Vault van project '%s': %d sleutel(s) in de oude opzet, maar '%s' bestaat al; zie het draaiboek",
                project,
                len(values),
                SHARED_VAULT_SECRET_NAME,
            )
            results["operations"].append(f"vault: {len(values)} oude sleutel(s) niet verplaatst, zie het draaiboek")
            return
        for key in values:
            await connector.delete_key(project, key)
        results["operations"].append(f"vault: {len(values)} sleutel(s) verplaatst naar {SHARED_VAULT_SECRET_NAME}")

    async def _export_keys(self, connector: OpenBaoConnector, project: str) -> int:
        """Write every key of *project* as ONE json object in the backup bucket.

        Returns the number of keys exported. An empty vault writes nothing: an object full of
        nothing is a copy nobody needs and still a copy of a path.

        Raises ``MinioError`` when the write fails, which stops the wipe above it.

        Whatever is still under the prefix in root travels along in its own field: a project
        that is deleted before its first processing on this release never moved, and the wipe
        below takes that prefix too.
        """
        keys = await connector.list_keys(project)
        legacy = await connector.list_legacy_keys(project)
        if not keys and not legacy:
            return 0
        document = {
            "project": project,
            "exported_at": datetime.now(UTC).isoformat(),
            "keys": {key: await connector.read_key(project, key) for key in keys},
            "legacy_keys": {key: await connector.read_legacy_key(project, key) for key in legacy},
        }

        minio = MinioConnector()
        await minio.configure_alias(
            _BACKUP_ALIAS,
            settings.BACKUP_S3_ENDPOINT,
            settings.BACKUP_S3_ACCESS_KEY,
            settings.BACKUP_S3_SECRET_KEY,
            secure=settings.BACKUP_S3_USE_TLS,
        )
        bucket = get_backup_bucket_name(project)
        # Project with only vault has no bucket; create_bucket needed to avoid export failure.
        await minio.create_bucket(_BACKUP_ALIAS, bucket)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        await minio.put_object(
            _BACKUP_ALIAS,
            bucket,
            f"{EXPORT_PREFIX}/{project}/{stamp}.json",
            json.dumps(document, indent=2, sort_keys=True),
        )
        # The count, never the names: a log line is read by more people than the vault is.
        logger.info("Vault van project '%s' geexporteerd: %d sleutel(s)", project, len(keys) + len(legacy))
        return len(keys) + len(legacy)


def _entity_name(email: str) -> str:
    """The entity name of one person, the same one in every project they are a member of.

    Per PERSON and not per project: an alias name is unique per auth mount, so a second
    entity with an alias on the same address takes that alias over and leaves the first
    with none (measured on OpenBao 2.7.2). That member would then see nothing in the vault
    of their other project. What is per project is the GROUP, which carries the policy and
    names this entity as a member.

    The name becomes a path segment at OpenBao, and the shape of the address is held by
    ``EMAIL_PATTERN`` (schema and form both) plus the path guard in the connector.
    """
    return f"zad-{email}"


def _members_by_role(project_data: dict[str, Any]) -> dict[str, set[str]]:
    """Which email addresses hold which role, out of the project file.

    People only: a service account has no account in the realm people log in with, so an
    entity for one could never be reached.
    """
    found: dict[str, set[str]] = {}
    for member in human_members_from_data(project_data):
        email = str(member.get("email") or "").strip().lower()
        if not email:
            continue
        roles = member.get("roles") or ([member["role"]] if member.get("role") else [])
        for role in roles if isinstance(roles, list) else [roles]:
            found.setdefault(str(role), set()).add(email)
    return found


def _pod_subjects(project_data: dict[str, Any]) -> dict[str, str]:
    """Per deployment on this cluster, the ``sub`` claim of the pods of that deployment.

    Built from the same helpers the manifests use, so the binding cannot name a namespace or
    a service account that does not exist. One service account AND one namespace per project,
    so this claim is the same for every deployment of a project: the binding keeps the
    projects apart, and what keeps two deployments apart is the policy on their role.
    """
    account = generate_project_service_account_name(str(project_data.get("name") or ""))
    subjects: dict[str, str] = {}
    for deployment in project_data.get("deployments", []) or []:
        if not isinstance(deployment, dict) or deployment.get("cluster") != settings.CLUSTER_MANAGER:
            continue
        name = deployment.get("name")
        namespace = deployment.get("namespace")
        if not name or not namespace:
            continue
        prefixed = get_prefixed_namespace(str(deployment["cluster"]), str(namespace))
        subjects[str(name)] = f"system:serviceaccount:{prefixed}:{account}"
    return subjects


async def ensure_platform_setup(connector: OpenBaoConnector) -> None:
    """The login of the PEOPLE into the vault: the two Keycloak clients, the OIDC mount
    and the Secret the authorization wall reads. Belongs to the cluster, not to a project,
    so ZAD's vault setup is in one place and cannot drift. Idempotent.

    The kv mount and the JWT login of the pods are NOT here: OpenBao lays those down
    itself when it initializes (the initialize block in its ConfigMap), because OPI
    needs that same login to get in at all.
    """
    endpoint = vault_endpoint(settings.CLUSTER_MANAGER)
    if endpoint is None:
        raise OpenBaoNotConfiguredError(f"cluster '{settings.CLUSTER_MANAGER}' heeft geen OpenBao")

    # The namespace every project's namespace hangs under. OpenBao's self-initialization lays
    # it down on a fresh cluster, but that block runs once, so a cluster that was already
    # initialized gets it here.
    await connector.ensure_namespace_parent()

    # The people: Keycloak issues their token, so OPI creates the client and hands
    # OpenBao its credentials over the API. They are never in git and never in a
    # Kubernetes Secret, because nothing but OpenBao needs them.
    keycloak = await create_keycloak_connector()
    realm = extract_realm_from_discovery_url(settings.OIDC_DISCOVERY_URL)
    if not realm:
        raise OpenBaoNotConfiguredError(
            "OIDC_DISCOVERY_URL ontbreekt of noemt geen realm, dus de vault weet niet waar mensen op inloggen"
        )
    issuer_url = f"{settings.KEYCLOAK_URL}/realms/{realm}"
    redirect_uris = [
        f"{endpoint.ui_url}/ui/vault/auth/{OIDC_MOUNT}/oidc/callback",
        f"{endpoint.ui_url}/oidc/callback",
    ]
    client = await keycloak.create_oidc_client(
        realm_name=realm,
        client_id=OIDC_CLIENT_ID,
        client_name="OpenBao",
        redirect_uris=redirect_uris,
    )
    await connector.ensure_auth_mount(OIDC_MOUNT, "oidc")
    # The only method the login screen offers, so it is also the preselected one and a
    # member has no choice to make there.
    await connector.tune_auth_mount(OIDC_MOUNT, {"listing_visibility": "unauth"})
    await connector.write_auth_config(
        OIDC_MOUNT,
        {
            "oidc_discovery_url": issuer_url,
            "oidc_client_id": OIDC_CLIENT_ID,
            "oidc_client_secret": client["secret"],
            "default_role": OIDC_ROLE,
        },
    )
    await connector.put_jwt_role(
        OIDC_MOUNT,
        OIDC_ROLE,
        {
            "role_type": "oidc",
            # The email is the username in this realm (the platform blueprint maps it
            # from the upstream claim and makes it the username), so it is unique and it
            # is what the entity aliases are keyed on.
            "user_claim": "email",
            "allowed_redirect_uris": redirect_uris,
            "token_ttl": settings.OPENBAO_HUMAN_TOKEN_TTL,
            "token_max_ttl": settings.OPENBAO_HUMAN_TOKEN_TTL,
        },
    )

    # The wall in front of the UI: its client secret DOES need a Kubernetes Secret,
    # because oauth2-proxy reads it from its environment.
    wall = await keycloak.create_oidc_client(
        realm_name=realm,
        client_id=WALL_CLIENT_ID,
        client_name="OpenBao authorization wall",
        redirect_uris=[f"{endpoint.ui_url}/oauth2/callback"],
    )
    await _write_wall_secret(wall["clientId"], wall["secret"], issuer_url, endpoint.namespace)
    await _write_wall_signin_configmap(endpoint.namespace)
    await _remove_clients_from_platform_realm(keycloak, realm)

    # What the login step exchanges the id token of the wall on. Bound to the audience of
    # the wall's own client, so the access token of the same session is refused (measured
    # on 2.7.2, RC-562 B1) and only a token the wall issued gets through.
    await connector.put_jwt_role(
        OIDC_MOUNT,
        WALL_ROLE,
        {
            "role_type": "jwt",
            # The same claim as the interactive role, so one entity alias serves both.
            "user_claim": "email",
            "bound_audiences": [wall["clientId"]],
            "bound_issuer": issuer_url,
            "token_ttl": settings.OPENBAO_HUMAN_TOKEN_TTL,
            "token_max_ttl": settings.OPENBAO_HUMAN_TOKEN_TTL,
        },
    )

    logger.info("Vault: de OIDC-login, de wall-client en de inlogstap staan klaar")


async def _write_wall_secret(client_id: str, client_secret: str, issuer_url: str, namespace: str) -> None:
    """Put the wall's client credentials and issuer in its Secret, applied straight away.

    The issuer travels along, so no manifest has to name a realm.
    """
    with tempfile.TemporaryDirectory(dir=settings.TEMP_DIR) as temp_dir:
        template_path = Path(__file__).parent.parent.parent / "manifests" / "generic-secret.yaml.to-sops.jinja"
        manifest = ManifestGenerator().create_manifest_file(
            template_path=str(template_path),
            values={
                "name": WALL_SECRET_NAME,
                "namespace": namespace,
                "secret_type": "oidc-credentials",
                "secret_pairs": {
                    "OIDC_CLIENT_ID": client_id,
                    "OIDC_CLIENT_SECRET": client_secret,
                    "OIDC_ISSUER_URL": issuer_url,
                },
                "secret_annotations": {
                    "operations-manager.rig/managed": "true",
                    "operations-manager.rig/purpose": "OIDC client credentials for the OpenBao authorization wall",
                },
            },
            output_dir=temp_dir,
            output_filename=f"{WALL_SECRET_NAME}-secret.yaml",
            use_sops=False,
        )
        await KubectlConnector().apply_manifest(manifest)


async def _write_wall_signin_configmap(namespace: str) -> None:
    """The sign-in and error pages of the wall in front of the vault, applied straight away.

    The SAME template as the authorization wall of a project renders them, so the card a
    member sees in front of the vault is the card they know and there is no second copy to
    keep in step. Written by OPI and not laid down in git, because the wall of a project
    gets its ConfigMap the same way.
    """
    manifest = render_template(
        "sidecar-authorization-wall.yaml.jinja",
        {
            "section": "configmap",
            "name": WALL_DEPLOYMENT_NAME,
            "namespace": namespace,
            "authorization_wall": {},
        },
    )
    with tempfile.TemporaryDirectory(dir=settings.TEMP_DIR) as temp_dir:
        path = Path(temp_dir) / f"{WALL_DEPLOYMENT_NAME}-oauth2-signin.yaml"
        path.write_text(manifest)
        await KubectlConnector().apply_manifest(str(path))


async def _remove_clients_from_platform_realm(keycloak: KeycloakConnector, realm: str) -> None:
    """Drop the two clients an earlier release created in the platform realm.

    Runs here: the only place that knows both realms, and ``delete_client_by_client_id``
    is idempotent.
    """
    if realm == settings.KEYCLOAK_DEFAULT_REALM:
        return
    for client_id in (OIDC_CLIENT_ID, WALL_CLIENT_ID):
        await keycloak.delete_client_by_client_id(settings.KEYCLOAK_DEFAULT_REALM, client_id)
