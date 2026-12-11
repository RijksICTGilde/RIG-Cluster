"""The OpenBao policies of a project, generated out of the rule register.

There is no second list of who may do what in the vault: the policies are a projection of
the grants on the three vault actions in ``opi/core/authz/rules.py``, so the matrix on
"/rollen" stays the one statement about it and a changed grant changes the policy on the
next provision.
"""

from __future__ import annotations

from opi.connectors.openbao import KV_MOUNT, project_namespace
from opi.core.authz.actions import Action
from opi.core.authz.engine import Role, effective_roles, rule_for
from opi.utils.naming import SHARED_VAULT_SECRET_NAME

#: Name of the OIDC auth mount people log in on, and of the JWT mount a pod logs in on.
#: Two mounts and not one: they are two different token issuers, and a mount carries one.
OIDC_MOUNT = "oidc"
JWT_MOUNT = "jwt"

#: The JWT role OPI itself logs in on, and the policy that role carries. Both are written
#: by OpenBao's self-initialization (the initialize block in its config.hcl), so these two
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


def policy_name(project: str, role: Role) -> str:
    """The policy of one role on one project.

    The ``zad-`` prefix is load-bearing: OPI's own management policy only opens policies
    that carry it, so OPI cannot write a policy about anything else (risk 3 of the plan).
    """
    return f"zad-project-{project}-{role.value}"


def group_name(project: str, role: Role) -> str:
    """The identity group that carries that policy. One per role per project."""
    return f"zad-project-{project}-{role.value}"


#: What separates the project from the deployment in a pod name. An underscore and not a
#: dash: both names are made of lowercase letters, digits and dashes, so with a dash project
#: ``foo`` deployment ``bar`` and project ``foo-bar`` land on the same name, and provisioning
#: one project would then delete the live role of the other.
_POD_NAME_SEPARATOR = "_"


def pod_policy_name(project: str, deployment: str) -> str:
    """The policy the pods of one deployment log in under."""
    return f"zad-project-{project}{_POD_NAME_SEPARATOR}{deployment}-pods"


def pod_role_name(project: str, deployment: str) -> str:
    """The JWT role the pods of one deployment log in under."""
    return f"zad-project-{project}{_POD_NAME_SEPARATOR}{deployment}"


def legacy_pod_policy_name(project: str) -> str:
    """The project-wide pod policy of the release before this one.

    Still named here because it has to be REMOVED: it grants read on the whole project
    folder, so leaving it behind would keep one deployment able to read another's secret.
    """
    return f"zad-project-{project}-pods"


def legacy_pod_role_name(project: str) -> str:
    """The project-wide pod role of the release before this one. See above."""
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


#: What the UI of OpenBao reads to draw a page, per path the capability it needs. Without
#: these three the screen still works, but it loads with a 403 in the browser console for
#: each of them (measured on 2.7.2, RC-562 A5).
_UI_READ_PATHS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("sys/capabilities-self", ("update",)),
    ("sys/internal/ui/resultant-acl", ("read",)),
    (f"{KV_MOUNT}/config", ("read",)),
)


def generate_policy(project: str, role: Role) -> str:
    """The HCL of one role's policy on one project's vault.

    The policy itself stays in ROOT and carries the project's namespace in its PATHS. That
    is what lets one login on one auth mount give access inside a namespace: an identity
    group lives in one namespace and cannot have an entity from another as a member
    (measured on 2.7.2, RC-562 A3).

    Empty when the role opens nothing, which is what ``human_roles`` already filters on.
    """
    namespace = project_namespace(project)
    metadata = _capabilities_for(role, _METADATA_CAPABILITIES)
    data = _capabilities_for(role, _DATA_CAPABILITIES)
    blocks = [f"# Gegenereerd uit opi/core/authz/rules.py voor rol '{role.value}'. Niet met de hand wijzigen.\n"]
    if metadata:
        # Two blocks: listing the mount itself needs the capability on that path, and
        # everything under it needs the wildcard.
        blocks.append(_rule(f"{namespace}/{KV_MOUNT}/metadata", ("list",)))
        blocks.append(_rule(f"{namespace}/{KV_MOUNT}/metadata/*", metadata))
        blocks.extend(_rule(f"{namespace}/{path}", capabilities) for path, capabilities in _UI_READ_PATHS)
    if data:
        blocks.append(_rule(f"{namespace}/{KV_MOUNT}/data/*", data))
    return "\n".join(blocks)


def generate_pod_policy(project: str, deployment: str) -> str:
    """The HCL the pods of one deployment log in under: read on its own two secrets.

    Two paths and no wildcard, so a pod cannot reach the secret of another deployment. The
    ``subkeys`` path next to the data path is what lets the init container ask which keys a
    secret holds; it answers the names with a ``null`` for every value.
    """
    namespace = project_namespace(project)
    blocks = [f"# Gegenereerd voor de pods van deployment '{deployment}'. Niet met de hand wijzigen.\n"]
    for secret in (SHARED_VAULT_SECRET_NAME, deployment):
        blocks.append(_rule(f"{namespace}/{KV_MOUNT}/data/{secret}", ("read",)))
        blocks.append(_rule(f"{namespace}/{KV_MOUNT}/subkeys/{secret}", ("read",)))
    return "\n".join(blocks)
