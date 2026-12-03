"""The OpenBao policies of a project, generated out of the rule register.

There is no second list of who may do what in the vault: the policies are a projection of
the grants on the three vault actions in ``opi/core/authz/rules.py``, so the matrix on
"/rollen" stays the one statement about it and a changed grant changes the policy on the
next provision.
"""

from __future__ import annotations

from opi.connectors.openbao import KV_MOUNT
from opi.core.authz.actions import Action
from opi.core.authz.engine import Role, effective_roles, rule_for

#: Name of the OIDC auth mount people log in on, and of the JWT mount a pod logs in on.
#: Two mounts and not one: they are two different token issuers, and a mount carries one.
OIDC_MOUNT = "oidc"
JWT_MOUNT = "jwt"

#: The JWT role OPI itself logs in on, and the policy that role carries. Both are written
#: by OpenBao's self-initialization (the initialize block in its ConfigMap), so these two
#: names and that block have to say the same thing.
OPERATIONS_MANAGER_ROLE = "zad-operations-manager"

#: Which OpenBao capabilities each vault action amounts to, on the data path and on the
#: metadata path. Metadata holds the key NAMES and their version history, data holds the
#: values; that split is what lets a viewer see WHAT is in the vault without seeing it.
_DATA_CAPABILITIES: dict[Action, tuple[str, ...]] = {
    Action.VAULT_READ: ("read",),
    Action.VAULT_WRITE: ("create", "update", "patch", "delete"),
}
_METADATA_CAPABILITIES: dict[Action, tuple[str, ...]] = {
    Action.VAULT_LIST: ("list", "read"),
    Action.VAULT_WRITE: ("delete",),
}

#: The order capabilities are written in, so a regenerated policy is byte-identical to the
#: one that is already there and a reader can diff two of them.
_CAPABILITY_ORDER = ("list", "read", "create", "update", "patch", "delete", "deny")

#: Keys under this segment belong to one deployment and are phase 3. A pod of the project
#: may not read them, so its policy denies the subtree explicitly: OpenBao matches the most
#: specific path, so a deny on the deeper path beats the read on the wider one.
DEPLOYMENTS_SEGMENT = "deployments"


def policy_name(project: str, role: Role) -> str:
    """The policy of one role on one project.

    The ``zad-`` prefix is load-bearing: OPI's own management policy only opens policies
    that carry it, so OPI cannot write a policy about anything else (risk 3 of the plan).
    """
    return f"zad-project-{project}-{role.value}"


def group_name(project: str, role: Role) -> str:
    """The identity group that carries that policy. One per role per project."""
    return f"zad-project-{project}-{role.value}"


def pod_policy_name(project: str) -> str:
    """The policy the pods of one project log in under."""
    return f"zad-project-{project}-pods"


def pod_role_name(project: str) -> str:
    """The JWT role the pods of one project log in under."""
    return f"zad-project-{project}"


def roles_with(action: Action) -> frozenset[Role]:
    """Which roles a grant of *action* opens, with ``INCLUDES`` worked out.

    The CI roles drop out: they are only ever held by a service account, a service account
    has no account in the realm people log in with, and a policy for a role that could
    never hold one would claim otherwise. Same test as ``check_register``.
    """
    opens = {grant.role for grant in rule_for(action).grants}
    return frozenset(role for role in Role if not role.value.endswith("-ci") and effective_roles({role}) & opens)


def human_roles() -> tuple[Role, ...]:
    """The roles that get a policy and a group, in a fixed order.

    A role that opens no vault action gets neither: an empty policy is a claim that
    something was arranged.
    """
    opened = roles_with(Action.VAULT_LIST) | roles_with(Action.VAULT_READ) | roles_with(Action.VAULT_WRITE)
    return tuple(role for role in Role if role in opened)


def _rule(path: str, capabilities: tuple[str, ...]) -> str:
    """One HCL path block."""
    ordered = [capability for capability in _CAPABILITY_ORDER if capability in capabilities]
    rendered = ", ".join(f'"{capability}"' for capability in ordered)
    return f'path "{path}" {{\n  capabilities = [{rendered}]\n}}\n'


def _capabilities_for(role: Role, table: dict[Action, tuple[str, ...]]) -> tuple[str, ...]:
    """Everything *role* may do on one of the two paths, folded together."""
    found: set[str] = set()
    for action, capabilities in table.items():
        if role in roles_with(action):
            found.update(capabilities)
    return tuple(found)


def generate_policy(project: str, role: Role) -> str:
    """The HCL of one role's policy on one project's vault.

    Empty when the role opens nothing, which is what ``human_roles`` already filters on.
    """
    metadata = _capabilities_for(role, _METADATA_CAPABILITIES)
    data = _capabilities_for(role, _DATA_CAPABILITIES)
    blocks = [f"# Gegenereerd uit opi/core/authz/rules.py voor rol '{role.value}'. Niet met de hand wijzigen.\n"]
    if metadata:
        # Two blocks: listing the project's own path needs the capability on that path
        # itself, and everything under it needs the wildcard. Deliberately no list on
        # "kv/metadata/projects": that would show the names of every other project.
        blocks.append(_rule(f"{KV_MOUNT}/metadata/projects/{project}", ("list",)))
        blocks.append(_rule(f"{KV_MOUNT}/metadata/projects/{project}/*", metadata))
    if data:
        blocks.append(_rule(f"{KV_MOUNT}/data/projects/{project}/*", data))
    return "\n".join(blocks)


def generate_pod_policy(project: str) -> str:
    """The HCL the pods of *project* log in under: read, and nothing else.

    Reading only, and not under ``deployments/``: that subtree is per deployment and is
    phase 3, and a pod of this project reading another deployment's keys would make
    phase 3 a migration instead of an addition.
    """
    return "\n".join(
        [
            f"# Gegenereerd voor de pods van project '{project}'. Niet met de hand wijzigen.\n",
            _rule(f"{KV_MOUNT}/data/projects/{project}/*", ("read",)),
            _rule(f"{KV_MOUNT}/data/projects/{project}/{DEPLOYMENTS_SEGMENT}/*", ("deny",)),
        ]
    )
