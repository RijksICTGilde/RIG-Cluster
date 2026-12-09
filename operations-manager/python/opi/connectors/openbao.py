"""Connector for the OpenBao API.

The ONE place OPI talks to OpenBao: policies, groups, entities, auth roles, and exports.
Never reads vault values; ZAD arranges access, teams decide content. No value or token in logs.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiohttp

from opi.connectors.http import client_session
from opi.core.connect_retry import retry_on_connect_error

logger = logging.getLogger(__name__)

#: How long a call may keep trying to connect. A pod swap of OpenBao leaves the Service
#: without an endpoint for a moment, and without this margin that costs a whole rollout.
#: The same budget and the same helper as the mail and ArgoCD connectors.
OPENBAO_CONNECT_RETRY_SECONDS = 30.0

#: Budget for one call. OpenBao writes its Raft log to disk, so an acknowledged write has
#: been through a quorum.
OPENBAO_REQUEST_TIMEOUT_SECONDS = 30.0

#: Mount path of the kv v2 engine, which every project has its own of inside its namespace.
KV_MOUNT = "kv"

#: Namespace every project's namespace sits under, so one management policy with ``+`` as a
#: wildcard covers every project and OPI reaches nothing in root. Laid down by OpenBao's
#: self-initialization (the initialize block in its ConfigMap), so this name and that block
#: have to say the same thing.
NAMESPACE_PARENT = "zad"

#: What kv v2 answers a check-and-set write whose version does not match, which for
#: ``cas=0`` means the key is already there.
CAS_MISMATCH = "check-and-set parameter did not match the current version"

#: What ``sys/mounts`` answers when the engine is already mounted there. A 400 and not a
#: 409, and reading the mount back first is no alternative: an absent mount answers 400 too
#: (measured on 2.7.2, 09-12-2026).
MOUNT_IN_USE = "path is already in use"

#: How long deleting a namespace may take. OpenBao answers the DELETE with
#: ``{"status":"in-progress"}`` and clears the contents behind it, so the wipe of a project
#: is only done when the namespace is gone.
NAMESPACE_DELETE_TIMEOUT_SECONDS = 60.0

#: How often that is checked.
NAMESPACE_DELETE_POLL_SECONDS = 0.5

#: Margin on a token's lifetime: a token is renewed this many seconds before it expires,
#: so a call cannot start on a token that dies while it is in flight.
TOKEN_RENEWAL_MARGIN_SECONDS = 60.0


class OpenBaoError(RuntimeError):
    """OpenBao refused a call, or could not answer it."""


class OpenBaoUnavailableError(OpenBaoError):
    """OpenBao was unreachable: a platform outage, not a project's.

    A separate type because a caller has to be able to tell it apart from a refusal: a
    refusal is a fact to act on, an outage is something to try again. It is never "does not
    exist".
    """


class OpenBaoPermissionDeniedError(OpenBaoError):
    """OpenBao refused the call with a 403.

    Its own type because it is also the answer to an expired token, which is a reason to
    log in again rather than to fail.
    """


class OpenBaoNotConfiguredError(OpenBaoError):
    """No OpenBao is configured for this cluster, or OPI cannot log in to it.

    Raised rather than silently skipped: policies that were never written leave a project
    member without access, and they only find out when they try the UI.
    """


def quoted_path(path: str) -> str:
    """The API path with every segment percent-encoded, the slashes between them kept.

    A guard for every caller at once: an interpolated value can no longer open a query
    string or a fragment, and a path that climbs with ``..`` is refused rather than sent.
    So a value out of a project file cannot pick the endpoint of a call that carries OPI's
    management token. Encoding the dots would not do: yarl resolves ``%2E%2E`` as a dot
    segment too.
    """
    segments = [segment for segment in path.strip("/").split("/") if segment]
    if any(segment in (".", "..") for segment in segments):
        raise OpenBaoError(f"dot segment in OpenBao path: {path}")
    return "/".join(quote(segment, safe="") for segment in segments)


def project_namespace(project: str) -> str:
    """The OpenBao namespace of one project.

    A namespace and not a path prefix: it is a real boundary, so two projects whose names
    differ only in a separator cannot reach into each other, and an empty one still exists.
    """
    return f"{NAMESPACE_PARENT}/{project}"


def metadata_path(project: str) -> str:
    """The kv metadata path of one project's keys. Names, never values."""
    return f"{project_namespace(project)}/{KV_MOUNT}/metadata"


def data_path(project: str) -> str:
    """The kv data path of one project's keys."""
    return f"{project_namespace(project)}/{KV_MOUNT}/data"


def legacy_metadata_path(project: str) -> str:
    """Where a project's key NAMES sat before the namespaces: a prefix in root.

    Named here because the keys have to be MOVED out of it; see
    ``VaultManager._migrate_to_namespace``.
    """
    return f"{KV_MOUNT}/metadata/projects/{project}"


def legacy_data_path(project: str) -> str:
    """Where a project's key VALUES sat before the namespaces. See above."""
    return f"{KV_MOUNT}/data/projects/{project}"


@dataclass(frozen=True)
class OpenBaoLogin:
    """How OPI gets a vault token: the JWT mount, the role on it, and the token it offers.

    The three always travel together, and the role plus the mount are written by OpenBao's
    own self-initialization.
    """

    mount: str
    role: str
    #: File with the projected service-account token of OPI's pod, read per login because
    #: the kubelet replaces it before it expires.
    token_file: str


class OpenBaoConnector:
    """Talks to the OpenBao API over HTTP, logged in as OPI's own service account."""

    def __init__(self, base_url: str, login: OpenBaoLogin, verify_tls: bool = True) -> None:
        self.base_url = base_url.rstrip("/")
        self._login_with = login
        self._verify_tls = verify_tls
        #: The vault token and when it expires; also how _login works without one.
        self._token: str | None = None
        self._token_expires_at = 0.0

    async def _ensure_token(self) -> None:
        """Log in when there is no token, or when the one there is about to expire."""
        if self._token is None or time.monotonic() >= self._token_expires_at:
            await self._login()

    async def _login(self) -> None:
        """Exchange the projected service-account token for a vault token."""
        token_file = Path(self._login_with.token_file)
        try:
            jwt = token_file.read_text().strip()
        except OSError as error:
            raise OpenBaoNotConfiguredError(
                f"OPI kan zijn serviceaccount-token voor de vault niet lezen ({token_file}): {error}"
            ) from error
        path = f"auth/{self._login_with.mount}/login"
        payload = {"role": self._login_with.role, "jwt": jwt}
        self._token = None

        async def _once() -> dict[str, Any] | None:
            return await self._single_request("POST", path, payload, False)

        try:
            body = await retry_on_connect_error(_once, OPENBAO_CONNECT_RETRY_SECONDS, path)
        except (aiohttp.ClientError, TimeoutError, OSError) as error:
            raise OpenBaoUnavailableError(f"De vault van het platform is niet bereikbaar ({path}: {error})") from error
        auth = (body or {}).get("auth") or {}
        if not auth.get("client_token"):
            raise OpenBaoNotConfiguredError(f"OpenBao gaf geen token terug op rol '{self._login_with.role}'")
        self._token = str(auth["client_token"])
        lifetime = float(auth.get("lease_duration") or 0.0)
        self._token_expires_at = time.monotonic() + max(lifetime - TOKEN_RENEWAL_MARGIN_SECONDS, 0.0)
        logger.info("Vault: logged in with role '%s'", self._login_with.role)

    async def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        allow_missing: bool = False,
    ) -> dict[str, Any] | None:
        """One API call. ``allow_missing`` turns a 404 into ``None``.

        An OpenBao that does not answer becomes an ``OpenBaoUnavailableError`` here. Without
        that translation aiohttp's transport error escapes every caller that counts on
        ``OpenBaoError``, and a platform outage reaches the user as a failure of their own
        project.
        """
        try:
            try:
                return await self._attempt(method, path, payload, allow_missing)
            except OpenBaoPermissionDeniedError:
                # A revoked token answers the same as a real refusal, so log in again once;
                # a second 403 is the refusal it then is.
                self._token = None
                return await self._attempt(method, path, payload, allow_missing)
        except (aiohttp.ClientError, TimeoutError, OSError) as error:
            raise OpenBaoUnavailableError(
                "De vault van het platform is niet bereikbaar, dit ligt niet aan je project "
                f"({method} {path}: {error or type(error).__name__})"
            ) from error

    async def _attempt(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None,
        allow_missing: bool,
    ) -> dict[str, Any] | None:
        """One API call on the current token, connect errors retried."""
        await self._ensure_token()

        async def _once() -> dict[str, Any] | None:
            return await self._single_request(method, path, payload, allow_missing)

        return await retry_on_connect_error(_once, OPENBAO_CONNECT_RETRY_SECONDS, f"{method} {path}")

    async def _single_request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None,
        allow_missing: bool,
    ) -> dict[str, Any] | None:
        """One API call, without retries and without translating transport errors."""
        url = f"{self.base_url}/v1/{quoted_path(path)}"
        headers = {"X-Vault-Token": self._token} if self._token else {}
        async with (
            client_session(OPENBAO_REQUEST_TIMEOUT_SECONDS, ssl=self._verify_tls) as session,
            session.request(method, url, json=payload, headers=headers) as response,
        ):
            if response.status == 404 and allow_missing:
                return None
            if response.status == 403:
                raise OpenBaoPermissionDeniedError(f"{method} {path} returned 403: {await self._errors(response)}")
            if response.status >= 400:
                raise OpenBaoError(f"{method} {path} returned {response.status}: {await self._errors(response)}")
            if response.status == 204 or not await response.text():
                return {}
            body = await response.json(content_type=None)
            return body if isinstance(body, dict) else {"data": body}

    @staticmethod
    async def _errors(response: aiohttp.ClientResponse) -> str:
        """The ``errors`` list of a refusal as one line, truncated.

        Only the ``errors`` field, never the whole body: a write carries the thing being
        written, and OpenBao echoes parts of a refused request back. The field itself says
        what is wrong.
        """
        try:
            body = await response.json(content_type=None)
        except aiohttp.ClientError, ValueError:
            return ""
        errors = body.get("errors") if isinstance(body, dict) else None
        return "; ".join(str(error) for error in errors)[:200] if errors else ""

    async def is_ready(self) -> bool:
        """Whether OpenBao answers its own health endpoint as initialized and unsealed."""
        try:
            health = await self._request("GET", "sys/health", allow_missing=True)
        except OpenBaoError:
            return False
        return bool(health and health.get("initialized") and not health.get("sealed"))

    # The auth mounts. The kv engine is not here: OpenBao mounts it itself when it
    # initializes, because OPI's own login already hangs off that initialization.

    async def ensure_auth_mount(self, mount: str, method: str) -> None:
        """Enable auth method *method* at *mount*, unless it is already there."""
        mounts = await self._request("GET", "sys/auth")
        if f"{mount}/" in ((mounts or {}).get("data") or {}):
            return
        await self._request("POST", f"sys/auth/{mount}", {"type": method})

    async def write_auth_config(self, mount: str, config: dict[str, Any]) -> None:
        """Write the configuration of an auth mount. Replaces what is there."""
        await self._request("POST", f"auth/{mount}/config", config)

    async def tune_auth_mount(self, mount: str, tuning: dict[str, Any]) -> None:
        """Change the tunable settings of an auth mount, such as its listing visibility.

        A separate call and not a field of ``ensure_auth_mount``: a mount that is already
        there is never re-created, so its tuning would then never be applied.
        """
        await self._request("POST", f"sys/auth/{mount}/tune", tuning)

    async def read_auth_config(self, mount: str) -> dict[str, Any] | None:
        """The configuration of an auth mount, or None when the mount has none."""
        found = await self._request("GET", f"auth/{mount}/config", allow_missing=True)
        return None if found is None else dict(found.get("data") or {})

    # The namespace of a project, and the kv engine inside it

    async def ensure_namespace_parent(self) -> None:
        """The namespace the namespace of every project hangs under, created when absent.

        The only namespace OPI may touch in root, and only create and read: removing it would
        take the vault of every project in one call.
        """
        await self._request("POST", f"sys/namespaces/{NAMESPACE_PARENT}")

    async def ensure_project_namespace(self, project: str) -> None:
        """The namespace of *project* with its own kv v2 engine, created when absent.

        Both calls are replay-safe. Creating a namespace that is already there answers the
        same record with the same uuid and leaves its contents alone, and a mount that is
        already there answers ``MOUNT_IN_USE`` (both measured on 2.7.2, 09-12-2026).
        """
        await self._request("POST", f"{NAMESPACE_PARENT}/sys/namespaces/{project}")
        try:
            await self._request(
                "POST",
                f"{project_namespace(project)}/sys/mounts/{KV_MOUNT}",
                {"type": "kv", "options": {"version": "2"}},
            )
        except OpenBaoError as error:
            if MOUNT_IN_USE not in str(error):
                raise

    async def delete_project_namespace(self, project: str) -> None:
        """Remove the namespace of *project*, and wait until it is gone.

        That takes everything in it: the kv engine, the secrets and every version of them
        (measured on 2.7.2). Waiting is the point: OpenBao answers the DELETE with
        ``in-progress`` and clears the contents behind it, so returning early would report a
        wipe that has not happened.
        """
        path = f"{NAMESPACE_PARENT}/sys/namespaces/{project}"
        await self._request("DELETE", path, allow_missing=True)
        deadline = time.monotonic() + NAMESPACE_DELETE_TIMEOUT_SECONDS
        while await self._request("GET", path, allow_missing=True) is not None:
            if time.monotonic() >= deadline:
                raise OpenBaoError(f"namespace '{project_namespace(project)}' is na het verwijderen niet verdwenen")
            await asyncio.sleep(NAMESPACE_DELETE_POLL_SECONDS)

    # Policies

    async def write_policy(self, name: str, policy: str) -> None:
        """Create or replace a policy. Replacing is the point: the policy is generated."""
        await self._request("PUT", f"sys/policies/acl/{name}", {"policy": policy})

    async def read_policy(self, name: str) -> str | None:
        """The HCL of a policy, or None when it does not exist."""
        found = await self._request("GET", f"sys/policies/acl/{name}", allow_missing=True)
        return None if found is None else str((found.get("data") or {}).get("policy") or "")

    async def delete_policy(self, name: str) -> None:
        """Remove a policy. Already gone is a normal outcome."""
        await self._request("DELETE", f"sys/policies/acl/{name}", allow_missing=True)

    # Identity: entities, their aliases, and the groups the policies hang off

    async def ensure_entity(self, name: str) -> str:
        """The id of the entity called *name*, created when it does not exist yet."""
        existing = await self._request("GET", f"identity/entity/name/{name}", allow_missing=True)
        if existing is not None:
            return str((existing.get("data") or {})["id"])
        created = await self._request("POST", f"identity/entity/name/{name}", {})
        if created and (data := created.get("data")):
            return str(data["id"])
        # A POST on an entity that already exists answers 204 without a body, so read it
        # back rather than treat the empty answer as a failure.
        reread = await self._request("GET", f"identity/entity/name/{name}")
        return str(((reread or {}).get("data") or {})["id"])

    async def ensure_entity_alias(self, entity_id: str, mount_accessor: str, alias_name: str) -> None:
        """Couple a login name on one auth mount to this entity.

        Replay-safe: an alias that already points at this entity is left alone, and one on
        the same mount with another name is updated instead of doubled.
        """
        entity = await self._request("GET", f"identity/entity/id/{entity_id}")
        for alias in ((entity or {}).get("data") or {}).get("aliases", []) or []:
            if alias.get("mount_accessor") != mount_accessor:
                continue
            if alias.get("name") == alias_name:
                return
            await self._request(
                "POST",
                f"identity/entity-alias/id/{alias['id']}",
                {"canonical_id": entity_id, "mount_accessor": mount_accessor, "name": alias_name},
            )
            return
        await self._request(
            "POST",
            "identity/entity-alias",
            {"canonical_id": entity_id, "mount_accessor": mount_accessor, "name": alias_name},
        )

    async def put_group(self, name: str, policies: list[str], member_entity_ids: list[str]) -> None:
        """Create or replace an internal group with exactly these policies and members.

        Replace and not merge: the project file is the truth about who is a member, so a
        member who left has to disappear here on the next run.
        """
        await self._request(
            "POST",
            f"identity/group/name/{name}",
            {"type": "internal", "policies": policies, "member_entity_ids": member_entity_ids},
        )

    async def delete_group(self, name: str) -> None:
        """Remove a group. Already gone is a normal outcome."""
        await self._request("DELETE", f"identity/group/name/{name}", allow_missing=True)

    async def mount_accessor(self, mount: str) -> str:
        """The accessor of an auth mount, which an entity alias is keyed on.

        Raises ``OpenBaoNotConfiguredError`` when the mount is absent: an alias on a mount
        that does not exist would silently never match a login.
        """
        mounts = await self._request("GET", "sys/auth")
        entry = ((mounts or {}).get("data") or {}).get(f"{mount}/")
        if not isinstance(entry, dict) or not entry.get("accessor"):
            raise OpenBaoNotConfiguredError(f"auth mount '{mount}/' bestaat niet in deze OpenBao")
        return str(entry["accessor"])

    # Auth roles

    async def put_jwt_role(self, mount: str, name: str, role: dict[str, Any]) -> None:
        """Create or replace a role on a JWT or OIDC auth mount.

        One method for both: OpenBao's OIDC method is the JWT method with another login
        flow, and the role endpoint is the same.
        """
        await self._request("POST", f"auth/{mount}/role/{name}", role)

    async def read_jwt_role(self, mount: str, name: str) -> dict[str, Any] | None:
        """A role on a JWT auth mount, or None when it does not exist."""
        found = await self._request("GET", f"auth/{mount}/role/{name}", allow_missing=True)
        return None if found is None else dict(found.get("data") or {})

    async def delete_jwt_role(self, mount: str, name: str) -> None:
        """Remove a role from a JWT auth mount. Already gone is a normal outcome."""
        await self._request("DELETE", f"auth/{mount}/role/{name}", allow_missing=True)

    # The keys themselves: names always, values only for the export on project deletion

    async def list_keys(self, project: str) -> list[str]:
        """Every key of this project, relative to its path and sub-paths included.

        Recursive, because a member may put a key in a sub-path: the policy of a writing
        role ends in ``*``, and that matches a ``/`` too. An export or a wipe that only read
        the top level would leave such a key behind, so a new project of the same name would
        inherit it. Names, never values.

        A project with no vault content yields an empty list rather than an error: a vault
        nobody filled in yet is a normal state.
        """
        return await self._list_keys_under(metadata_path(project), "")

    async def _list_keys_under(self, base: str, prefix: str) -> list[str]:
        """The key names under ``base/prefix``, every sub-path walked in turn."""
        # Without the strip the path ends in a slash, and OpenBao reads that as another,
        # empty path segment.
        found = await self._request("LIST", f"{base}/{prefix}".rstrip("/"), allow_missing=True)
        names = ((found or {}).get("data") or {}).get("keys", []) or []
        keys: list[str] = []
        for name in (str(name) for name in names):
            # A trailing slash marks a sub-path, not a key.
            if name.endswith("/"):
                keys.extend(await self._list_keys_under(base, f"{prefix}{name}"))
            else:
                keys.append(f"{prefix}{name}")
        return keys

    async def create_key_if_absent(self, project: str, key: str, data: dict[str, str]) -> bool:
        """Write *key* only when the project has nothing there yet; says whether it wrote.

        Two guards, and the ACL is the stronger one. A write to a path that already holds
        something is an UPDATE to OpenBao, and OPI's policy grants only ``create`` on the key
        paths, so OpenBao refuses it with a 403 (measured on 2.7.2, 08-12-2026). The
        check-and-set on version 0 says the same thing engine-side and keeps holding if a
        later policy ever adds ``update``. Either way nothing can replace a value a team put
        there, and OPI needs no ``read`` for it.

        So a refusal here means "already there" and not "something is wrong". A cluster whose
        policy has no ``create`` at all answers the same way and lays nothing down; the sign
        of that is a project whose empty path still gives a 404, and the step for it is in
        ``docs/operations/openbao.md``.
        """
        try:
            await self._request("POST", f"{data_path(project)}/{key}", {"options": {"cas": 0}, "data": data})
        except OpenBaoPermissionDeniedError:
            return False
        except OpenBaoError as error:
            if CAS_MISMATCH in str(error):
                return False
            raise
        return True

    async def read_key(self, project: str, key: str) -> dict[str, Any] | None:
        """The values of one key, or None when it does not exist.

        One of the two paths that read a value: the export that precedes deleting a project
        (besluit 8), and the one-off move of the keys of the previous layout into the shared
        secret. OPI's own policy opens this on nothing else.
        """
        return await self._read_at(f"{data_path(project)}/{key}")

    async def _read_at(self, path: str) -> dict[str, Any] | None:
        """The values a kv v2 data path holds, or None when there is nothing there."""
        found = await self._request("GET", path, allow_missing=True)
        return None if found is None else dict((found.get("data") or {}).get("data") or {})

    async def delete_key(self, project: str, key: str) -> None:
        """Remove one key of this project, metadata and every version with it."""
        await self._request("DELETE", f"{metadata_path(project)}/{key}", allow_missing=True)

    # The keys of the layout before the namespaces, in root. Only the move out of it reads
    # these; see ``VaultManager._migrate_to_namespace``.

    async def list_legacy_keys(self, project: str) -> list[str]:
        """Every key this project still has under the prefix in root."""
        return await self._list_keys_under(legacy_metadata_path(project), "")

    async def read_legacy_key(self, project: str, key: str) -> dict[str, Any] | None:
        """The values of one key under the prefix in root."""
        return await self._read_at(f"{legacy_data_path(project)}/{key}")

    async def delete_legacy_key(self, project: str, key: str) -> None:
        """Remove one key under the prefix in root, every version with it."""
        await self._request("DELETE", f"{legacy_metadata_path(project)}/{key}", allow_missing=True)
