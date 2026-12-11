"""OpenBaoConnector against a fake OpenBao: the branches a mock would hide.

Mounts, policies and roles are idempotent writes, so what matters is whether a call that
is already satisfied skips the write. Entities and aliases are replay-safe in a less
obvious way (a second create answers 204 with no body, an alias on the mount is updated
rather than doubled), and those are exactly the paths this file exists to pin. A connect
failure has to come back as ``OpenBaoUnavailableError``, never the raw aiohttp error,
because callers branch on that type to tell an outage apart from a refusal.

The fake sits at the ``aiohttp.ClientSession`` boundary (the pattern of
``tests/test_argo_connect_retry.py``) rather than behind a real HTTP server: OpenBao's
``LIST`` method is not one aiohttp's own server parser accepts, which would make the fake
server lie about a connector bug that is not there.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import patch
from uuid import uuid4

import aiohttp
import pytest
from aiohttp.client_reqrep import ConnectionKey
from opi.connectors import openbao as openbao_module
from opi.connectors.openbao import (
    OpenBaoConnector,
    OpenBaoError,
    OpenBaoLogin,
    OpenBaoNotConfiguredError,
    OpenBaoUnavailableError,
)

if TYPE_CHECKING:
    from pathlib import Path

PROJECT = "sample"


def _connect_error() -> aiohttp.ClientConnectorError:
    """The exact failure a TCP connect that never succeeds raises, the same helper as
    ``tests/test_argo_connect_retry.py`` uses for the same shape of outage."""
    key = ConnectionKey(
        host="openbao", port=8200, is_ssl=False, ssl=False, proxy=None, proxy_auth=None, proxy_headers_hash=None
    )
    return aiohttp.ClientConnectorError(key, OSError(111, "Connect call failed"))


class _FakeResponse:
    def __init__(self, status: int, body: Any) -> None:
        self.status = status
        self._body = body

    async def text(self) -> str:
        return "" if self._body is None else json.dumps(self._body)

    async def json(self, content_type: str | None = None) -> Any:
        return self._body


class _FakeRequest:
    def __init__(self, outcome: _FakeResponse | Exception) -> None:
        self._outcome = outcome

    async def __aenter__(self) -> _FakeResponse:
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome

    async def __aexit__(self, *args: Any) -> bool:
        return False


class FakeOpenBao:
    """Just enough of the OpenBao HTTP API to drive the connector's own branches."""

    def __init__(self) -> None:
        self.mounts: set[str] = set()
        self.auth_mounts: dict[str, str] = {}  # mount -> accessor
        self.auth_configs: dict[str, dict[str, Any]] = {}
        self.auth_tunings: dict[str, dict[str, Any]] = {}
        self.policies: dict[str, str] = {}
        self.entities: dict[str, dict[str, Any]] = {}  # name -> {id, aliases}
        self.groups: dict[str, dict[str, Any]] = {}
        self.roles: dict[tuple[str, str], dict[str, Any]] = {}
        self.kv: dict[str, dict[str, Any]] = {}  # "project/key" -> data, inside the project's namespace
        self.legacy_kv: dict[str, dict[str, Any]] = {}  # "project/key" -> data, under the prefix in root
        self.namespaces: set[str] = set()
        self.namespace_parent = False
        self.namespace_mounts: set[tuple[str, str]] = set()  # (project, mount)
        self.sealed = False
        self.calls: list[tuple[str, str]] = []
        self.fail_next_with: Exception | None = None
        #: Vault tokens handed out by a login, newest last, and how long one lives.
        self.issued_tokens: list[str] = []
        self.token_lifetime = 3600
        #: Tokens that have stopped working: a call carrying one answers 403, the way
        #: OpenBao answers a revoked or expired token.
        self.revoked_tokens: set[str] = set()
        #: Names whose NEXT entity-by-name GET answers 404 even though the entity
        #: exists, to simulate the race ensure_entity's own reread-after-204 guards.
        self.hide_from_get_once: set[str] = set()
        #: The token the call being handled carried, set by the fake session.
        self.token_in_use = ""
        #: Called right after a login handed out a token, for a test that has to change
        #: state at that moment.
        self.on_login: Any = None

    def session(self) -> _FakeSession:
        return _FakeSession(self)

    @property
    def calls_after_login(self) -> list[tuple[str, str]]:
        """Every call but the login, which precedes the first call of any test."""
        return [call for call in self.calls if not call[1].endswith("/login")]

    def handle(  # noqa: PLR0912, PLR0915  # one dispatch table for every endpoint the connector calls, not real logic
        self, method: str, path: str, payload: dict[str, Any] | None
    ) -> _FakeResponse:
        self.calls.append((method, path))
        parts = path.split("/")

        if parts[0] == "auth" and parts[2:3] == ["login"] and method == "POST":
            token = f"vault-token-{len(self.issued_tokens) + 1}"
            self.issued_tokens.append(token)
            if self.on_login is not None:
                self.on_login(method, path, payload)
            return _FakeResponse(200, {"auth": {"client_token": token, "lease_duration": self.token_lifetime}})
        if self.token_in_use in self.revoked_tokens:
            return _FakeResponse(403, {"errors": ["permission denied"]})

        if path == "sys/health":
            return _FakeResponse(200, {"initialized": True, "sealed": self.sealed})
        if path == "sys/mounts" and method == "GET":
            return _FakeResponse(200, {"data": {f"{m}/": {} for m in self.mounts}})
        if parts[:2] == ["sys", "mounts"] and method == "POST":
            self.mounts.add(parts[2])
            return _FakeResponse(204, None)
        if path == "sys/auth" and method == "GET":
            return _FakeResponse(200, {"data": {f"{m}/": {"accessor": acc} for m, acc in self.auth_mounts.items()}})
        if parts[:2] == ["sys", "auth"] and parts[3:4] == ["tune"] and method == "POST":
            self.auth_tunings[parts[2]] = payload or {}
            return _FakeResponse(204, None)
        if parts[:2] == ["sys", "auth"] and method == "POST":
            self.auth_mounts[parts[2]] = f"accessor-{parts[2]}"
            return _FakeResponse(204, None)
        if parts[0] == "auth" and parts[2:3] == ["config"]:
            mount = parts[1]
            if method == "POST":
                self.auth_configs[mount] = payload or {}
                return _FakeResponse(204, None)
            config = self.auth_configs.get(mount)
            return _FakeResponse(404, None) if config is None else _FakeResponse(200, {"data": config})
        if parts[:3] == ["sys", "policies", "acl"]:
            name = parts[3]
            if method == "PUT":
                self.policies[name] = (payload or {})["policy"]
                return _FakeResponse(204, None)
            if method == "DELETE":
                self.policies.pop(name, None)
                return _FakeResponse(204, None)
            policy = self.policies.get(name)
            return _FakeResponse(404, None) if policy is None else _FakeResponse(200, {"data": {"policy": policy}})
        if parts[:3] == ["identity", "entity", "name"]:
            name = parts[3]
            if method == "GET":
                if name in self.hide_from_get_once:
                    self.hide_from_get_once.discard(name)
                    return _FakeResponse(404, None)
                entity = self.entities.get(name)
                return (
                    _FakeResponse(404, None) if entity is None else _FakeResponse(200, {"data": {"id": entity["id"]}})
                )
            if method == "POST":
                if name in self.entities:
                    # OpenBao answers a repeated create with 204 and no body.
                    return _FakeResponse(204, None)
                entity_id = str(uuid4())
                self.entities[name] = {"id": entity_id, "aliases": []}
                return _FakeResponse(200, {"data": {"id": entity_id}})
        if parts[:3] == ["identity", "entity", "id"] and method == "GET":
            entity_id = parts[3]
            for entity in self.entities.values():
                if entity["id"] == entity_id:
                    return _FakeResponse(200, {"data": {"aliases": entity["aliases"]}})
            return _FakeResponse(404, None)
        if path == "identity/entity-alias" and method == "POST":
            for entity in self.entities.values():
                if entity["id"] == (payload or {}).get("canonical_id"):
                    alias_id = str(uuid4())
                    entity["aliases"].append(
                        {"id": alias_id, "mount_accessor": payload["mount_accessor"], "name": payload["name"]}
                    )
                    return _FakeResponse(200, {"data": {"id": alias_id}})
            return _FakeResponse(400, {"errors": ["unknown canonical_id"]})
        if parts[:3] == ["identity", "entity-alias", "id"] and method == "POST":
            alias_id = parts[3]
            for entity in self.entities.values():
                for alias in entity["aliases"]:
                    if alias["id"] == alias_id:
                        alias["name"] = payload["name"]
                        alias["mount_accessor"] = payload["mount_accessor"]
                        return _FakeResponse(204, None)
            return _FakeResponse(400, {"errors": ["unknown alias"]})
        if parts[:3] == ["identity", "group", "name"]:
            name = parts[3]
            if method == "POST":
                self.groups[name] = payload or {}
                return _FakeResponse(204, None)
            if method == "DELETE":
                self.groups.pop(name, None)
                return _FakeResponse(204, None)
        if parts[0] == "auth" and parts[2:3] == ["role"]:
            mount, name = parts[1], parts[3]
            if method == "POST":
                self.roles[(mount, name)] = payload or {}
                return _FakeResponse(204, None)
            if method == "DELETE":
                self.roles.pop((mount, name), None)
                return _FakeResponse(204, None)
            role = self.roles.get((mount, name))
            return _FakeResponse(404, None) if role is None else _FakeResponse(200, {"data": role})
        if parts == ["sys", "namespaces", openbao_module.NAMESPACE_PARENT] and method == "POST":
            self.namespace_parent = True
            return _FakeResponse(200, {"data": {"path": f"{openbao_module.NAMESPACE_PARENT}/"}})
        if parts[:3] == [openbao_module.NAMESPACE_PARENT, "sys", "namespaces"] and len(parts) >= 4:
            name = parts[3]
            if method == "POST":
                self.namespaces.add(name)
                return _FakeResponse(200, {"data": {"path": f"{openbao_module.NAMESPACE_PARENT}/{name}/"}})
            if method == "DELETE":
                # OpenBao clears the contents behind the answer, so the fake does the same
                # thing the connector waits for: the namespace is gone on the next read.
                self.namespaces.discard(name)
                self.namespace_mounts = {entry for entry in self.namespace_mounts if entry[0] != name}
                self.kv = {key: value for key, value in self.kv.items() if not key.startswith(f"{name}/")}
                return _FakeResponse(200, {"data": {"status": "in-progress"}})
            if method == "GET":
                if name not in self.namespaces:
                    return _FakeResponse(404, None)
                return _FakeResponse(200, {"data": {"path": f"{openbao_module.NAMESPACE_PARENT}/{name}/"}})
        if parts[0] == openbao_module.NAMESPACE_PARENT and len(parts) >= 4:
            return self._handle_in_namespace(method, parts[1], parts[2:], payload)
        if parts[:3] == ["kv", "metadata", "projects"] and method == "LIST" and len(parts) >= 4:
            prefix = "/".join(parts[3:]) + "/"
            children = set()
            for stored in self.legacy_kv:
                if not stored.startswith(prefix):
                    continue
                rest = stored[len(prefix) :]
                children.add(rest.split("/", 1)[0] + "/" if "/" in rest else rest)
            return (
                _FakeResponse(404, None) if not children else _FakeResponse(200, {"data": {"keys": sorted(children)}})
            )
        if parts[:3] == ["kv", "metadata", "projects"] and method == "DELETE" and len(parts) >= 5:
            self.legacy_kv.pop("/".join(parts[3:]), None)
            return _FakeResponse(204, None)
        if parts[:3] == ["kv", "data", "projects"] and method == "GET" and len(parts) >= 5:
            value = self.legacy_kv.get("/".join(parts[3:]))
            return _FakeResponse(404, None) if value is None else _FakeResponse(200, {"data": {"data": value}})
        raise AssertionError(f"unhandled fake call: {method} {path}")

    def _handle_in_namespace(
        self, method: str, project: str, parts: list[str], payload: dict[str, Any] | None
    ) -> _FakeResponse:
        """A call inside the namespace of one project, with the namespace already stripped."""
        if parts[:2] == ["sys", "mounts"] and method == "POST" and len(parts) >= 3:
            if (project, parts[2]) in self.namespace_mounts:
                return _FakeResponse(400, {"errors": [f"{openbao_module.MOUNT_IN_USE} at {parts[2]}/"]})
            self.namespace_mounts.add((project, parts[2]))
            return _FakeResponse(204, None)
        if parts[:2] == ["kv", "metadata"] and method == "LIST":
            return self._list_kv(f"{project}/" + "/".join(parts[2:]))
        if parts[:2] == ["kv", "metadata"] and method == "DELETE" and len(parts) >= 3:
            self.kv.pop(f"{project}/" + "/".join(parts[2:]), None)
            return _FakeResponse(204, None)
        if parts[:2] == ["kv", "data"] and len(parts) >= 3:
            key = f"{project}/" + "/".join(parts[2:])
            if method == "POST":
                if ((payload or {}).get("options") or {}).get("cas") == 0 and key in self.kv:
                    return _FakeResponse(400, {"errors": [openbao_module.CAS_MISMATCH]})
                self.kv[key] = (payload or {}).get("data") or {}
                return _FakeResponse(200, {"data": {"version": 1}})
            if method == "GET":
                value = self.kv.get(key)
                return _FakeResponse(404, None) if value is None else _FakeResponse(200, {"data": {"data": value}})
        raise AssertionError(f"unhandled fake call in namespace {project}: {method} {'/'.join(parts)}")

    def _list_kv(self, prefix: str) -> _FakeResponse:
        """One entry per immediate child, a sub-path carrying the trailing slash a directory
        does, the way real OpenBao answers a LIST."""
        prefix = prefix.rstrip("/") + "/"
        children: set[str] = set()
        for stored in self.kv:
            if not stored.startswith(prefix):
                continue
            rest = stored[len(prefix) :]
            children.add(rest.split("/", 1)[0] + "/" if "/" in rest else rest)
        if not children:
            return _FakeResponse(404, None)
        return _FakeResponse(200, {"data": {"keys": sorted(children)}})


class _FakeSession:
    def __init__(self, fake: FakeOpenBao) -> None:
        self._fake = fake

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    def request(self, method: str, url: str, json: dict[str, Any] | None = None, headers: Any = None) -> _FakeRequest:
        if self._fake.fail_next_with is not None:
            error, self._fake.fail_next_with = self._fake.fail_next_with, None
            return _FakeRequest(error)
        path = url.split("/v1/", 1)[1]
        self._fake.token_in_use = (headers or {}).get("X-Vault-Token", "")
        return _FakeRequest(self._fake.handle(method, path, json))


@pytest.fixture
def fake() -> FakeOpenBao:
    return FakeOpenBao()


@pytest.fixture
def token_file(tmp_path: Path) -> Path:
    """The projected service-account token OPI logs in with."""
    path = tmp_path / "token"
    path.write_text("a-service-account-token\n")
    return path


@pytest.fixture
def connector(fake: FakeOpenBao, token_file: Path) -> OpenBaoConnector:
    conn = OpenBaoConnector(
        "http://openbao.rig-system.svc:8200",
        OpenBaoLogin("jwt", "zad-operations-manager", str(token_file)),
    )
    patcher = patch.object(openbao_module, "client_session", lambda *a, **k: fake.session())
    patcher.start()
    try:
        yield conn
    finally:
        patcher.stop()


class TestMountsAreIdempotent:
    async def test_a_missing_auth_mount_is_enabled(self, connector: OpenBaoConnector, fake: FakeOpenBao) -> None:
        await connector.ensure_auth_mount("jwt", "jwt")
        assert fake.auth_mounts == {"jwt": "accessor-jwt"}

    async def test_an_existing_auth_mount_is_left_alone(self, connector: OpenBaoConnector, fake: FakeOpenBao) -> None:
        fake.auth_mounts["jwt"] = "accessor-jwt"
        await connector.ensure_auth_mount("jwt", "jwt")
        assert ("POST", "sys/auth/jwt") not in fake.calls


class TestLogin:
    """OPI has no static token: it logs in with the projected service-account token of its
    own pod, keeps that token, and gets a new one when it stops working."""

    async def test_the_first_call_logs_in_with_the_projected_token(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        await connector.read_policy("zad-whatever")

        assert fake.calls[0] == ("POST", "auth/jwt/login")
        assert fake.token_in_use == fake.issued_tokens[-1]

    async def test_a_second_call_reuses_the_token(self, connector: OpenBaoConnector, fake: FakeOpenBao) -> None:
        await connector.read_policy("zad-whatever")
        await connector.read_policy("zad-whatever")

        assert len(fake.issued_tokens) == 1

    async def test_an_expired_token_is_renewed_before_the_next_call(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        """A token whose whole lifetime fits inside the renewal margin counts as expired the
        moment it is handed out, so the next call logs in again without a failure first."""
        fake.token_lifetime = 0
        await connector.read_policy("zad-whatever")
        await connector.read_policy("zad-whatever")

        assert len(fake.issued_tokens) == 2

    async def test_a_revoked_token_is_answered_with_a_new_login(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        await connector.read_policy("zad-whatever")
        fake.revoked_tokens.add(fake.issued_tokens[-1])

        await connector.write_policy("zad-project-sample-viewer", 'path "kv/x" {}')

        assert len(fake.issued_tokens) == 2
        assert fake.policies == {"zad-project-sample-viewer": 'path "kv/x" {}'}

    async def test_a_second_refusal_is_a_refusal(self, connector: OpenBaoConnector, fake: FakeOpenBao) -> None:
        """Every token revoked: then the 403 is about the right and not about the token, and
        the caller has to see it rather than get a loop."""

        def revoke_everything(method: str, path: str, payload: dict[str, Any] | None) -> None:
            fake.revoked_tokens.update(fake.issued_tokens)

        fake.on_login = revoke_everything

        with pytest.raises(OpenBaoError, match="403"):
            await connector.write_policy("zad-project-sample-viewer", 'path "kv/x" {}')

    async def test_a_missing_token_file_says_so(self, fake: FakeOpenBao, tmp_path: Path) -> None:
        connector = OpenBaoConnector(
            "http://openbao.rig-system.svc:8200",
            OpenBaoLogin("jwt", "zad-operations-manager", str(tmp_path / "er-is-geen-token")),
        )
        with (
            patch.object(openbao_module, "client_session", lambda *a, **k: fake.session()),
            pytest.raises(OpenBaoNotConfiguredError, match="serviceaccount-token"),
        ):
            await connector.read_policy("zad-whatever")


class TestPolicyRoundTrip:
    async def test_a_written_policy_reads_back(self, connector: OpenBaoConnector) -> None:
        await connector.write_policy("zad-project-sample-viewer", 'path "kv/x" {}')
        assert await connector.read_policy("zad-project-sample-viewer") == 'path "kv/x" {}'

    async def test_a_missing_policy_reads_as_none(self, connector: OpenBaoConnector) -> None:
        assert await connector.read_policy("does-not-exist") is None

    async def test_deleting_a_policy_that_never_existed_does_not_raise(self, connector: OpenBaoConnector) -> None:
        await connector.delete_policy("does-not-exist")

    async def test_writing_again_replaces_rather_than_merges(self, connector: OpenBaoConnector) -> None:
        await connector.write_policy("p", "one")
        await connector.write_policy("p", "two")
        assert await connector.read_policy("p") == "two"


class TestEntities:
    async def test_a_new_entity_gets_an_id(self, connector: OpenBaoConnector) -> None:
        entity_id = await connector.ensure_entity("zad-sample-a@example.com")
        assert entity_id

    async def test_the_same_name_returns_the_same_id_on_a_second_call(self, connector: OpenBaoConnector) -> None:
        first = await connector.ensure_entity("zad-sample-a@example.com")
        second = await connector.ensure_entity("zad-sample-a@example.com")
        assert first == second

    async def test_a_create_that_loses_the_race_rereads_instead_of_failing(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        """Between ensure_entity's own GET and its POST, something else may have created
        the same entity: OpenBao then answers the POST with 204 and no body, which is not
        a failure and must not be read as one. The id has to come from a reread."""
        existing_id = await connector.ensure_entity("zad-sample-a@example.com")
        fake.hide_from_get_once.add("zad-sample-a@example.com")

        reread_id = await connector.ensure_entity("zad-sample-a@example.com")

        assert reread_id == existing_id

    async def test_two_different_names_get_two_different_ids(self, connector: OpenBaoConnector) -> None:
        one = await connector.ensure_entity("zad-sample-a@example.com")
        two = await connector.ensure_entity("zad-sample-b@example.com")
        assert one != two


class TestEntityAliases:
    async def test_a_first_alias_is_created(self, connector: OpenBaoConnector, fake: FakeOpenBao) -> None:
        entity_id = await connector.ensure_entity("e")
        await connector.ensure_entity_alias(entity_id, "accessor-oidc", "a@example.com")
        assert fake.entities["e"]["aliases"][0]["name"] == "a@example.com"

    async def test_the_same_alias_is_left_alone(self, connector: OpenBaoConnector, fake: FakeOpenBao) -> None:
        """Replay-safe: a second provision of the same member must not double the alias."""
        entity_id = await connector.ensure_entity("e")
        await connector.ensure_entity_alias(entity_id, "accessor-oidc", "a@example.com")
        await connector.ensure_entity_alias(entity_id, "accessor-oidc", "a@example.com")
        assert len(fake.entities["e"]["aliases"]) == 1

    async def test_a_changed_login_name_on_the_same_mount_updates_the_alias(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        """A rename in the realm must update the existing alias, not add a second one."""
        entity_id = await connector.ensure_entity("e")
        await connector.ensure_entity_alias(entity_id, "accessor-oidc", "old@example.com")
        await connector.ensure_entity_alias(entity_id, "accessor-oidc", "new@example.com")
        aliases = fake.entities["e"]["aliases"]
        assert len(aliases) == 1
        assert aliases[0]["name"] == "new@example.com"


class TestGroups:
    async def test_put_group_carries_the_policies_and_the_members(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        await connector.put_group("zad-project-sample-viewer", ["zad-project-sample-viewer"], ["id-1", "id-2"])
        assert fake.groups["zad-project-sample-viewer"]["member_entity_ids"] == ["id-1", "id-2"]

    async def test_replacing_a_group_drops_members_that_are_no_longer_passed(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        """A member who left the project file must disappear on the next provision."""
        await connector.put_group("g", ["p"], ["id-1", "id-2"])
        await connector.put_group("g", ["p"], ["id-1"])
        assert fake.groups["g"]["member_entity_ids"] == ["id-1"]

    async def test_deleting_a_group_that_never_existed_does_not_raise(self, connector: OpenBaoConnector) -> None:
        await connector.delete_group("does-not-exist")


class TestMountAccessor:
    async def test_the_accessor_of_an_existing_mount_is_returned(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        fake.auth_mounts["oidc"] = "accessor-oidc"
        assert await connector.mount_accessor("oidc") == "accessor-oidc"

    async def test_a_missing_mount_raises_not_configured(self, connector: OpenBaoConnector) -> None:
        """An alias on a mount that does not exist would silently never match a login."""
        with pytest.raises(OpenBaoNotConfiguredError):
            await connector.mount_accessor("oidc")


class TestJwtRoles:
    async def test_a_role_round_trips(self, connector: OpenBaoConnector) -> None:
        await connector.put_jwt_role("jwt", "zad-project-sample", {"role_type": "jwt"})
        role = await connector.read_jwt_role("jwt", "zad-project-sample")
        assert role is not None
        assert role["role_type"] == "jwt"

    async def test_a_missing_role_reads_as_none(self, connector: OpenBaoConnector) -> None:
        assert await connector.read_jwt_role("jwt", "does-not-exist") is None

    async def test_deleting_a_role_that_never_existed_does_not_raise(self, connector: OpenBaoConnector) -> None:
        await connector.delete_jwt_role("jwt", "does-not-exist")


class TestKeys:
    async def test_a_project_with_no_keys_lists_empty(self, connector: OpenBaoConnector) -> None:
        """A vault nobody filled in yet is a normal state, not an error."""
        assert await connector.list_keys(PROJECT) == []

    async def test_a_key_in_a_sub_path_is_listed_with_its_path(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        """The policy of a writing role ends in ``*``, which matches a ``/`` too, so a member
        may put a key in a sub-path. Listing has to walk it: what the export and the wipe do
        not see, stays behind for a next project of the same name."""
        fake.kv[f"{PROJECT}/sub/deeper/other-key"] = {"value": "v"}
        fake.kv[f"{PROJECT}/stripe-key"] = {"value": "v"}

        assert await connector.list_keys(PROJECT) == ["stripe-key", "sub/deeper/other-key"]

    async def test_reading_a_missing_key_returns_none(self, connector: OpenBaoConnector) -> None:
        assert await connector.read_key(PROJECT, "does-not-exist") is None

    async def test_reading_an_existing_key_returns_its_data(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        fake.kv[f"{PROJECT}/stripe-key"] = {"value": "secret"}
        assert await connector.read_key(PROJECT, "stripe-key") == {"value": "secret"}

    async def test_delete_key_removes_metadata_and_every_version(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        fake.kv[f"{PROJECT}/stripe-key"] = {"value": "v"}
        await connector.delete_key(PROJECT, "stripe-key")
        assert await connector.list_keys(PROJECT) == []

    async def test_deleting_a_key_that_never_existed_does_not_raise(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        await connector.delete_key(PROJECT, "does-not-exist")

    async def test_deleting_the_namespace_takes_every_key_with_it(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        """What keeps a project's keys apart is a namespace, so the wipe is one call and a
        key in a sub-path cannot be missed by it (measured on 2.7.2, RC-562 A6)."""
        fake.kv[f"{PROJECT}/stripe-key"] = {"value": "v"}
        fake.kv[f"{PROJECT}/sub/deeper/other-key"] = {"value": "v"}

        await connector.delete_project_namespace(PROJECT)

        assert fake.kv == {}
        assert PROJECT not in fake.namespaces

    async def test_deleting_a_namespace_that_is_not_there_does_not_raise(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        await connector.delete_project_namespace("never-existed")

    async def test_the_namespace_and_its_kv_engine_are_laid_down_once(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        """Both calls are replay-safe, so a processing round may repeat them: a mount that is
        already there answers 400 with MOUNT_IN_USE and that is not a failure."""
        await connector.ensure_project_namespace(PROJECT)
        await connector.ensure_project_namespace(PROJECT)

        assert PROJECT in fake.namespaces
        assert fake.namespace_mounts == {(PROJECT, "kv")}

    async def test_a_key_in_a_sub_path_reads_back_by_its_path(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        """What list_keys returns has to be readable as-is, or the export writes nothing."""
        fake.kv[f"{PROJECT}/sub/other-key"] = {"value": "secret"}
        assert await connector.read_key(PROJECT, "sub/other-key") == {"value": "secret"}


class TestCreateKeyIfAbsent:
    """RC-557: the key paths of a project are laid down so its vault prefix exists, and a
    value a team put there must survive every later processing round."""

    async def test_a_key_that_is_not_there_is_written(self, connector: OpenBaoConnector, fake: FakeOpenBao) -> None:
        assert await connector.create_key_if_absent(PROJECT, "STRIPE_KEY", {"marker": "x"}) is True
        assert fake.kv[f"{PROJECT}/STRIPE_KEY"] == {"marker": "x"}

    async def test_a_key_that_is_already_there_is_left_alone(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        """Check-and-set on version 0 is what makes that an engine-side guarantee: OPI needs
        no read to know it must not write."""
        fake.kv[f"{PROJECT}/STRIPE_KEY"] = {"value": "the-team-put-this-here"}

        assert await connector.create_key_if_absent(PROJECT, "STRIPE_KEY", {"marker": "x"}) is False
        assert fake.kv[f"{PROJECT}/STRIPE_KEY"] == {"value": "the-team-put-this-here"}

    async def test_the_write_carries_check_and_set_on_version_zero(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        payloads: list[dict[str, Any] | None] = []
        original = fake.handle

        def record(method: str, path: str, payload: dict[str, Any] | None) -> Any:
            if "/kv/data/" in path:
                payloads.append(payload)
            return original(method, path, payload)

        fake.handle = record  # type: ignore[method-assign]
        await connector.create_key_if_absent(PROJECT, "STRIPE_KEY", {"marker": "x"})

        assert payloads == [{"options": {"cas": 0}, "data": {"marker": "x"}}]

    async def test_a_refused_write_also_means_already_there(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        """A write to a path that holds something is an UPDATE to OpenBao, and OPI's policy
        grants only ``create`` on the key paths, so OpenBao answers 403 before the engine ever
        looks at the check-and-set (measured on 2.7.2, 08-12-2026)."""
        fake.handle = lambda *args: _FakeResponse(403, {"errors": ["permission denied"]})  # type: ignore[method-assign]

        assert await connector.create_key_if_absent(PROJECT, "STRIPE_KEY", {"marker": "x"}) is False

    async def test_another_refusal_is_not_swallowed(self, connector: OpenBaoConnector, fake: FakeOpenBao) -> None:
        """Only the version mismatch means "already there"; any other 4xx is a real failure."""
        fake.handle = lambda *args: _FakeResponse(400, {"errors": ["something else"]})  # type: ignore[method-assign]

        with pytest.raises(OpenBaoError):
            await connector.create_key_if_absent(PROJECT, "STRIPE_KEY", {"marker": "x"})


class TestAuthMountTuning:
    async def test_tuning_an_existing_mount_does_not_re_create_it(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        fake.auth_mounts["oidc"] = "accessor-oidc"

        await connector.tune_auth_mount("oidc", {"listing_visibility": "unauth"})

        assert fake.auth_tunings == {"oidc": {"listing_visibility": "unauth"}}
        assert fake.auth_mounts == {"oidc": "accessor-oidc"}


class TestIsReady:
    async def test_initialized_and_unsealed_is_ready(self, connector: OpenBaoConnector) -> None:
        assert await connector.is_ready() is True

    async def test_a_sealed_vault_is_not_ready(self, connector: OpenBaoConnector, fake: FakeOpenBao) -> None:
        fake.sealed = True
        assert await connector.is_ready() is False

    async def test_an_unreachable_vault_is_not_ready(self, connector: OpenBaoConnector, fake: FakeOpenBao) -> None:
        """is_ready swallows OpenBaoError rather than letting a probe crash its caller."""
        fake.fail_next_with = _connect_error()
        with patch.object(openbao_module, "OPENBAO_CONNECT_RETRY_SECONDS", 0.0):
            assert await connector.is_ready() is False


class TestErrorHandling:
    async def test_a_refusal_raises_openbao_error_with_the_message(self, connector: OpenBaoConnector) -> None:
        with pytest.raises(OpenBaoError, match="unknown canonical_id"):
            # No matching canonical_id makes the fake alias endpoint answer 400.
            await connector._request("POST", "identity/entity-alias", {"canonical_id": "nobody"})

    async def test_a_connect_failure_becomes_unavailable_and_not_the_raw_error(
        self, connector: OpenBaoConnector, fake: FakeOpenBao
    ) -> None:
        """Callers (vault_manager) branch on OpenBaoUnavailableError to tell a platform
        outage apart from a refusal, so the aiohttp error must never escape raw."""
        fake.fail_next_with = _connect_error()

        with patch.object(openbao_module, "OPENBAO_CONNECT_RETRY_SECONDS", 0.0), pytest.raises(OpenBaoUnavailableError):
            await connector._request("GET", "sys/health")


class TestPathQuoting:
    """A value in a path stays inside its own segment, whatever the caller interpolates.

    The schema keeps such an address out of a project file (RC-528), and this is the layer
    under it: it holds for every caller and every value that only gets a pattern later.
    """

    async def test_a_name_cannot_open_a_query_string(self, connector: OpenBaoConnector, fake: FakeOpenBao) -> None:
        """The measured attack parked the mandatory ``@domein`` behind a ``?``. Encoded, the
        whole address stays part of the path, so the endpoint is still the one the caller
        chose."""
        await connector.ensure_entity("a/sys/policies/acl/zad-evil?q@ex.nl")

        for _, path in fake.calls_after_login:
            assert path.startswith("identity/entity/name/")
            assert "?" not in path
            assert "#" not in path
            assert "%3F" in path
        assert fake.policies == {}

    async def test_a_dot_segment_never_leaves_opi(self, connector: OpenBaoConnector, fake: FakeOpenBao) -> None:
        """Encoding does not help here: yarl resolves ``%2E%2E`` as a dot segment just like
        ``..``, so the only way out of a climbing path is to refuse it."""
        with pytest.raises(OpenBaoError, match="dot segment"):
            await connector.ensure_entity("a/../../../../sys/policies/acl/zad-evil?q@ex.nl")

        assert fake.calls_after_login == []
