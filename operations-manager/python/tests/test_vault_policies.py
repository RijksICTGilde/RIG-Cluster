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
from opi.core.authz.actions import Action
from opi.core.authz.engine import Role
from opi.services.catalog.vault.policies import (
    generate_pod_policy,
    generate_policy,
    group_name,
    human_roles,
    pod_policy_name,
    policy_name,
    roles_with,
)

PROJECT = "sample"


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
    return _capabilities(policy, f"kv/metadata/projects/{PROJECT}/*")


def _data(policy: str) -> list[str]:
    return _capabilities(policy, f"kv/data/projects/{PROJECT}/*")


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

    def test_no_role_may_see_the_list_of_projects(self) -> None:
        """A ``list`` on kv/metadata/projects would give the names of every other project."""
        for role in human_roles():
            assert _capabilities(generate_policy(PROJECT, role), "kv/metadata/projects") == []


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
        assert _data(generate_pod_policy(PROJECT)) == ["read"]

    def test_a_pod_cannot_reach_the_keys_of_a_deployment(self) -> None:
        """That path is phase 3. An explicit deny, because OpenBao picks the most specific
        path: without this rule the ``read`` above would cover it too, and phase 3 would
        become a migration instead of an addition."""
        assert _capabilities(generate_pod_policy(PROJECT), f"kv/data/projects/{PROJECT}/deployments/*") == ["deny"]


class TestTheNames:
    def test_every_name_carries_the_zad_prefix(self) -> None:
        """OPI's management policy hangs off it: it may only write policies with this
        prefix, so a name without one is a policy OPI cannot set."""
        for role in human_roles():
            assert policy_name(PROJECT, role).startswith("zad-")
            assert group_name(PROJECT, role).startswith("zad-")
        assert pod_policy_name(PROJECT).startswith("zad-")

    def test_the_name_carries_the_project(self) -> None:
        """Two projects may never land on the same policy."""
        assert policy_name("one", Role.VIEWER) != policy_name("two", Role.VIEWER)
