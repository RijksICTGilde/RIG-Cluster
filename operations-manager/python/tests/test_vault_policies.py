"""A project's OpenBao policies are a projection of the role matrix.

Besluit 3 of the plan is a table: who sees the names, who reads the values, who writes. That
table is NOT written down twice. The policies are generated from the grants on
``vault.list``, ``vault.read`` and ``vault.write``, and what is measured here is that the
projection matches the table.

The value of this test is the reverse direction: widen a grant and the policy widens with
it, which shows up here instead of in a vault that shows more than it should.
"""

from __future__ import annotations

import pytest
from opi.connectors.openbao import project_namespace
from opi.core.authz.actions import Action
from opi.core.authz.engine import Role
from opi.services.catalog.vault.policies import (
    generate_pod_policy,
    generate_policy,
    group_name,
    human_roles,
    legacy_pod_policy_name,
    legacy_pod_role_name,
    pod_policy_name,
    pod_role_name,
    policy_name,
    roles_with,
)
from opi.utils.naming import SHARED_VAULT_SECRET_NAME

PROJECT = "sample"
DEPLOYMENT = "main"


def _capabilities(policy: str, path: str) -> list[str]:
    """The capabilities of one path out of the HCL, empty when the path is not in it."""
    for block in policy.split("path ")[1:]:
        name, _, rest = block.partition(" {")
        if name.strip().strip('"') != path:
            continue
        line = next(row for row in rest.splitlines() if "capabilities" in row)
        return [part.strip().strip('"') for part in line.split("[", 1)[1].split("]")[0].split(",") if part.strip()]
    return []


def _metadata(policy: str) -> list[str]:
    return _capabilities(policy, f"{project_namespace(PROJECT)}/kv/metadata/*")


def _data(policy: str) -> list[str]:
    return _capabilities(policy, f"{project_namespace(PROJECT)}/kv/data/*")


class TestTheTableOfBesluit3:
    def test_a_viewer_sees_the_names_and_not_the_values(self) -> None:
        policy = generate_policy(PROJECT, Role.VIEWER)
        assert "list" in _metadata(policy)
        assert _data(policy) == []

    @pytest.mark.parametrize("role", [Role.DEVELOPER, Role.OPS])
    def test_a_developer_and_ops_read_and_write(self, role: Role) -> None:
        data = _data(generate_policy(PROJECT, role))
        assert "read" in data
        assert {"create", "update", "delete"} <= set(data)

    def test_an_admin_sees_the_names_and_not_the_values(self) -> None:
        """Admin is user administration, and that happens in ZAD."""
        policy = generate_policy(PROJECT, Role.ADMIN)
        assert "list" in _metadata(policy)
        assert _data(policy) == []

    def test_no_role_reaches_outside_the_namespace_of_its_own_project(self) -> None:
        """Every path in the policy carries the namespace of this project, so there is no
        path that names another project and none that names the root or the parent."""
        prefix = f'path "{project_namespace(PROJECT)}/'
        for role in human_roles():
            for block in generate_policy(PROJECT, role).split("path ")[1:]:
                assert f"path {block}".startswith(prefix), block

    @pytest.mark.parametrize("role", [Role.VIEWER, Role.DEVELOPER, Role.OPS, Role.ADMIN])
    def test_a_role_that_sees_the_names_also_gets_the_three_paths_the_ui_reads(self, role: Role) -> None:
        """Without these three the UI still works, but every page loads with a 403 in the
        browser console for each of them (measured on 2.7.2, RC-562 A5)."""
        namespace = project_namespace(PROJECT)
        policy = generate_policy(PROJECT, role)

        assert _capabilities(policy, f"{namespace}/sys/capabilities-self") == ["update"]
        assert _capabilities(policy, f"{namespace}/sys/internal/ui/resultant-acl") == ["read"]
        assert _capabilities(policy, f"{namespace}/kv/config") == ["read"]


class TestTheCiRolesGetInNowhere:
    def test_there_is_no_policy_and_no_group_for_a_ci_role(self) -> None:
        """A service account has no account in the realm people log in with, so a policy for
        such a role would claim something that cannot happen."""
        assert Role.DEVELOPER_CI not in human_roles()
        assert Role.OPS_CI not in human_roles()

    @pytest.mark.parametrize("action", [Action.VAULT_LIST, Action.VAULT_READ, Action.VAULT_WRITE])
    def test_no_action_opens_for_a_ci_role(self, action: Action) -> None:
        assert Role.DEVELOPER_CI not in roles_with(action)
        assert Role.OPS_CI not in roles_with(action)


class TestThePodPolicy:
    def test_a_pod_reads_and_does_not_write(self) -> None:
        policy = generate_pod_policy(PROJECT, DEPLOYMENT)
        assert _capabilities(policy, f"{project_namespace(PROJECT)}/kv/data/{DEPLOYMENT}") == ["read"]
        assert _capabilities(policy, f"{project_namespace(PROJECT)}/kv/data/{SHARED_VAULT_SECRET_NAME}") == ["read"]

    def test_a_pod_also_reads_the_names_of_its_own_two_secrets(self) -> None:
        """The init container asks ``kv/subkeys`` which keys a secret holds, and that is a
        path of its own."""
        policy = generate_pod_policy(PROJECT, DEPLOYMENT)
        assert _capabilities(policy, f"{project_namespace(PROJECT)}/kv/subkeys/{DEPLOYMENT}") == ["read"]
        assert _capabilities(policy, f"{project_namespace(PROJECT)}/kv/subkeys/{SHARED_VAULT_SECRET_NAME}") == ["read"]

    def test_a_pod_cannot_reach_the_secret_of_another_deployment(self) -> None:
        """Two exact paths and no wildcard, so there is nothing to deny: anything the policy
        does not name is refused."""
        policy = generate_pod_policy(PROJECT, DEPLOYMENT)
        assert "ander" not in policy
        assert f"{project_namespace(PROJECT)}/kv/data/*" not in policy


class TestTheNames:
    def test_every_name_carries_the_zad_prefix(self) -> None:
        """OPI's management policy hangs off it: it may only write policies with this
        prefix, so a name without one is a policy OPI cannot set."""
        for role in human_roles():
            assert policy_name(PROJECT, role).startswith("zad-")
            assert group_name(PROJECT, role).startswith("zad-")
        assert pod_policy_name(PROJECT, DEPLOYMENT).startswith("zad-")
        assert pod_role_name(PROJECT, DEPLOYMENT).startswith("zad-")

    def test_the_name_carries_the_project(self) -> None:
        """Two projects may never land on the same policy."""
        assert policy_name("one", Role.VIEWER) != policy_name("two", Role.VIEWER)

    def test_a_project_with_a_dash_does_not_land_on_another_pod_name(self) -> None:
        """A project name and a deployment name are both lowercase letters, digits and
        dashes, so a dash between them would let project ``foo`` deployment ``bar`` and
        project ``foo-bar`` share a role, and provisioning one would delete the other's."""
        assert pod_role_name("foo", "bar") != legacy_pod_role_name("foo-bar")
        assert pod_policy_name("foo", "bar") != legacy_pod_policy_name("foo-bar")
        assert pod_role_name("foo", "bar") != pod_role_name("foo-bar", "bar")
        assert pod_policy_name("foo", "bar") != pod_policy_name("foo-bar", "bar")
