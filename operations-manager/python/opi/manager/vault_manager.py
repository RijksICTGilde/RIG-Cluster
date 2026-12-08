"""Manager for a project's own vault in OpenBao.

What OPI arranges is ACCESS, not content: the policies per role, the identity group each
role's members sit in, and the login role the project's pods use. It has no ``read`` on
``kv/data`` and never hands a value to anything (besluit 2 of the plan).

The one exception is deleting a project: then the keys are exported to the backup
destination first and wiped afterwards (besluit 8). That is the only path in this file that
reads a value, and OPI's own policy in OpenBao opens it on nothing else.
"""

from __future__ import annotations

import json
import logging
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
from opi.generation.manifests import ManifestGenerator
from opi.manager.backup.base import get_backup_bucket_name
from opi.manager.bootstrap.keycloak_setup import extract_realm_from_discovery_url
from opi.services.catalog.vault import project_keys
from opi.services.catalog.vault.endpoint import vault_endpoint
from opi.services.catalog.vault.policies import (
    JWT_MOUNT,
    OIDC_MOUNT,
    OPERATIONS_MANAGER_ROLE,
    generate_pod_policy,
    generate_policy,
    group_name,
    human_roles,
    pod_policy_name,
    pod_role_name,
    policy_name,
)
from opi.services.project_members import human_members_from_data
from opi.services.services_enums import ServiceType
from opi.utils.naming import generate_project_service_account_name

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

#: The role a person's OIDC login lands on. Carries no policy of its own: the identity
#: groups do, so what someone may do follows from their roles in the project file.
OIDC_ROLE = "zad"

#: The field the placeholder of an empty key carries, and what it holds. Deliberately NOT
#: ``value``: that is the field the init container reads, so a placeholder can never reach a
#: pod as a usable value and the pod reports the key as not yet filled, exactly as it does
#: for a key that is not there at all.
PLACEHOLDER_FIELD = "zad-nog-in-te-vullen"
PLACEHOLDER_TEXT = (
    "Deze sleutel is in ZAD opgegeven en staat hier klaar. Zet de waarde in een veld "
    "'value' en haal dit veld weg. Zolang er geen veld 'value' is, start de pod niet."
)

#: The entry that keeps a project's folder in existence: OpenBao knows no empty prefix, and
#: without a folder the link on the project page is a 404 and "Create secret" has no place
#: to start from.
FOLDER_MARKER_KEY = "LEESMIJ"
FOLDER_MARKER_FIELD = "uitleg"
FOLDER_MARKER_TEXT = (
    "Dit is de map van je project. Maak hier secrets aan met Create secret. Een pod krijgt "
    "alleen de sleutels die in ZAD bij de deployment zijn opgegeven, uit het veld 'value'."
)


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
        await self._ensure_human_access(connector, project_data, project, results)
        await self._ensure_pod_access(connector, project_data, project, results)
        await self._ensure_keys_exist(connector, project_data, project, results)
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
        project: str,
        results: dict[str, Any],
    ) -> None:
        """The JWT role the project's pods log in with.

        ONE role for the whole project, bound on the service accounts of every namespace the
        project has on this cluster. A pod of another project carries another subject, so the
        binding is what keeps the vaults apart.
        """
        endpoint = vault_endpoint(settings.CLUSTER_MANAGER)
        if endpoint is None:
            raise OpenBaoNotConfiguredError(f"cluster '{settings.CLUSTER_MANAGER}' heeft geen OpenBao")
        subjects = sorted(_pod_subjects(project_data))
        await connector.write_policy(pod_policy_name(project), generate_pod_policy(project))
        if not subjects:
            await connector.delete_jwt_role(JWT_MOUNT, pod_role_name(project))
            return
        await connector.put_jwt_role(
            JWT_MOUNT,
            pod_role_name(project),
            {
                "role_type": "jwt",
                "user_claim": "sub",
                "bound_audiences": [settings.OPENBAO_TOKEN_AUDIENCE],
                "bound_issuer": endpoint.token_issuer,
                "bound_subject": "",
                "bound_claims": {"sub": subjects},
                "token_policies": [pod_policy_name(project)],
                "token_ttl": settings.OPENBAO_TOKEN_TTL,
                "token_max_ttl": settings.OPENBAO_TOKEN_TTL,
                "token_no_default_policy": True,
            },
        )
        results["operations"].append(f"vault: pod-role met {len(subjects)} service account(s)")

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
        to take it away: as long as the project still has the service, only the keys of that
        deployment stop being mounted, and the pod role is rewritten with the namespaces that
        are left. Only a project that no longer has the service loses access entirely, and
        then the data goes too.
        """
        if self._uses_vault(project_data):
            result = await self.create_resources_for_project(project_data)
            result["trigger"] = "service_removal"
            return result
        result = await self.delete_resources_for_project(project_data)
        result["trigger"] = "service_removal"
        return result

    async def delete_resources_for_project(self, project_data: dict[str, Any]) -> dict[str, Any]:
        """Export the project's keys, then remove its data, policies, groups and role.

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

        await connector.delete_project_keys(project)
        for role in human_roles():
            await connector.delete_group(group_name(project, role))
            await connector.delete_policy(policy_name(project, role))
        await connector.delete_jwt_role(JWT_MOUNT, pod_role_name(project))
        await connector.delete_policy(pod_policy_name(project))
        results["operations"].append("vault: data, policies, groepen en pod-role verwijderd")
        return results

    async def _ensure_keys_exist(
        self,
        connector: OpenBaoConnector,
        project_data: dict[str, Any],
        project: str,
        results: dict[str, Any],
    ) -> None:
        """Lay down the folder marker and every key the project names, so the project's vault
        path is never an empty prefix.

        OpenBao does not know a prefix that holds nothing, so without this the link on the
        project page lands on a 404 and a member has to type a path to put a first value
        anywhere.

        The names that are already there are read first, which is what keeps this to one
        write per key that is genuinely new. A value is never touched even so:
        ``create_key_if_absent`` is refused on a key that appears in between.
        """
        keys = project_keys(project_data, settings.CLUSTER_MANAGER)
        present = set(await connector.list_keys(project))
        placeholder = {PLACEHOLDER_FIELD: PLACEHOLDER_TEXT}
        # Only an empty folder needs the marker: any key keeps the folder in existence.
        if not present and not keys:
            await connector.create_key_if_absent(project, FOLDER_MARKER_KEY, {FOLDER_MARKER_FIELD: FOLDER_MARKER_TEXT})
        created = sum(
            [await connector.create_key_if_absent(project, key, placeholder) for key in keys if key not in present]
        )
        # The count, never the names: a log line is read by more people than the vault is.
        results["operations"].append(f"vault: {created} van {len(keys)} sleutel(s) klaargezet")

    async def _export_keys(self, connector: OpenBaoConnector, project: str) -> int:
        """Write every key of *project* as ONE json object in the backup bucket.

        Returns the number of keys exported. An empty vault writes nothing: an object full of
        nothing is a copy nobody needs and still a copy of a path.

        Raises ``MinioError`` when the write fails, which stops the wipe above it.
        """
        keys = await connector.list_keys(project)
        if not keys:
            return 0
        values = {key: await connector.read_key(project, key) for key in keys}
        document = {
            "project": project,
            "exported_at": datetime.now(UTC).isoformat(),
            "keys": values,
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
        logger.info("Vault van project '%s' geexporteerd: %d sleutel(s)", project, len(keys))
        return len(keys)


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


def _pod_subjects(project_data: dict[str, Any]) -> set[str]:
    """The ``sub`` claims of the project's own service accounts, one per namespace.

    Built from the same helpers the manifests use, so the binding cannot name a namespace or
    a service account that does not exist.
    """
    account = generate_project_service_account_name(str(project_data.get("name") or ""))
    subjects = set()
    for deployment in project_data.get("deployments", []) or []:
        if not isinstance(deployment, dict) or deployment.get("cluster") != settings.CLUSTER_MANAGER:
            continue
        namespace = deployment.get("namespace")
        if not namespace:
            continue
        prefixed = get_prefixed_namespace(str(deployment["cluster"]), str(namespace))
        subjects.add(f"system:serviceaccount:{prefixed}:{account}")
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
            "token_ttl": settings.OPENBAO_TOKEN_TTL,
            "token_max_ttl": settings.OPENBAO_TOKEN_TTL,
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
    await _remove_clients_from_platform_realm(keycloak, realm)

    logger.info("Vault: de OIDC-login en de wall-client staan klaar")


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


async def _remove_clients_from_platform_realm(keycloak: KeycloakConnector, realm: str) -> None:
    """Drop the two clients an earlier release created in the platform realm.

    Runs here: the only place that knows both realms, and ``delete_client_by_client_id``
    is idempotent.
    """
    if realm == settings.KEYCLOAK_DEFAULT_REALM:
        return
    for client_id in (OIDC_CLIENT_ID, WALL_CLIENT_ID):
        await keycloak.delete_client_by_client_id(settings.KEYCLOAK_DEFAULT_REALM, client_id)
