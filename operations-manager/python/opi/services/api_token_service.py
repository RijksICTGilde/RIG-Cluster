"""Manage members and their tokens: who may do what, and what is a valid request.

A layer over :class:`opi.services.project_store.ProjectStore`, so the API and the form walk
the same path: the expiry date, the requester's role and the shape of a name live here and
not in a route.

Membership in the project file is the only source of what anyone may do here. A platform
admin who is not a member of this project manages no members and no tokens either: a token
is never more than the member it belongs to, and whoever is not a member has none.

Everything that happens here is a COMMIT on the project file, so issuing, revoking and
changing a role sit in the same reviewable history as the rest of a project.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

from opi.core.authz.engine import Role, effective_roles
from opi.core.config import settings
from opi.services.members import MemberKind
from opi.services.project_members import TOKEN_PREFIX, expiry_date, hash_of, is_expired, member_named
from opi.services.project_roles import roles_from_value
from opi.services.project_store import get_project_store

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

    from opi.services.project_service import ProjectUser

logger = logging.getLogger(__name__)

#: The roles a member can hold, as keys. Read from the register, so a role added there
#: cannot be forgotten here.
ROLES: tuple[str, ...] = tuple(role.value for role in Role)

#: The roles a new member gets preselected. A prefill and not a fixed grant: the admin who
#: adds the member chooses.
DEFAULT_ROLES: tuple[str, ...] = (Role.DEVELOPER.value,)

#: A service-account name is a DNS label: it travels along in the actor and in the git
#: trailer, so it has to be writable as a label everywhere.
NAME_PATTERN = re.compile(r"^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$")

_TOKEN_NAME_PATTERN = re.compile(r"^[\w .-]{1,64}$")


class TokenRequestRefusedError(Exception):
    """The request is invalid, or the requester may not make it. The message is for the user."""


def token_expiry(days: int, maximum: int) -> datetime:
    """The expiry date of a new token, or a refusal. There is no branch without an expiry."""
    if days < 1:
        raise TokenRequestRefusedError("Een token moet minstens een dag geldig zijn.")
    if days > maximum:
        raise TokenRequestRefusedError(f"Een token mag hoogstens {maximum} dagen geldig zijn.")
    return expiry_date(days)


def _member(project_name: str, name: str) -> ProjectUser | None:
    """The member of this project that goes by this name, or None when it is not there."""
    project = get_project_store().get(project_name)
    return member_named(project, name) if project is not None else None


def _roles_of(project_name: str, name: str) -> list[str]:
    """This member's current roles in this project; empty when it is not a member."""
    member = _member(project_name, name)
    return list(member.roles) if member is not None else []


def require_member(project_name: str, by: str) -> None:
    """Refuse whoever is not a member of this project, a platform admin included.

    Without this, a revoke on an EXISTING project was a silent no-op and on a non-existent
    one a 500, and that difference reads as "does this project name exist".
    """
    if not _roles_of(project_name, by):
        raise TokenRequestRefusedError("Je bent geen lid van dit project.")


def is_project_admin(project_name: str, name: str) -> bool:
    """Whether this member may manage the members and tokens of this project.

    For the interface, so a button reads the same source as the refusal behind it: a platform
    admin who is not a member gets False here and so does not see the buttons.
    """
    return Role.ADMIN in effective_roles(roles_from_value(_roles_of(project_name, name)))


def require_admin(project_name: str, by: str) -> None:
    if Role.ADMIN not in effective_roles(roles_from_value(_roles_of(project_name, by))):
        raise TokenRequestRefusedError("Alleen een beheerder van dit project kan dit doen.")


def _members(data: dict[str, Any]) -> list[dict[str, Any]]:
    members = data.get("users")
    if not isinstance(members, list):
        raise TokenRequestRefusedError("Dit projectbestand heeft geen ledenlijst.")
    return members


def find_member(data: dict[str, Any], name: str) -> dict[str, Any] | None:
    for member in _members(data):
        if not isinstance(member, dict):
            continue
        own = member.get("name") if member.get("type") == MemberKind.SERVICE_ACCOUNT.value else member.get("email")
        if str(own or "").lower() == name.lower():
            return member
    return None


def require_token_name(name: str) -> str:
    cleaned = name.strip()
    if not _TOKEN_NAME_PATTERN.match(cleaned):
        raise TokenRequestRefusedError("Geef het token een korte naam van letters, cijfers, spatie, punt of streepje.")
    return cleaned


def require_account_name(name: str) -> None:
    """Refuse a service-account name that cannot travel as a DNS label."""
    if not NAME_PATTERN.match(name):
        raise TokenRequestRefusedError(
            "Een naam bestaat uit kleine letters, cijfers en streepjes, en begint met een letter."
        )


def apply_add_service_account(data: dict[str, Any], name: str, roles: list[str]) -> None:
    """Put a service account in the member list of *data*; a name that is there stays as is."""
    if find_member(data, name) is not None:
        return
    _members(data).append({"type": MemberKind.SERVICE_ACCOUNT.value, "name": name, "roles": roles, "tokens": []})


def apply_remove_service_account(data: dict[str, Any], name: str) -> None:
    """Take a service account out of the member list of *data*. Its tokens go with it."""
    member = find_member(data, name)
    if member is None or member.get("type") != MemberKind.SERVICE_ACCOUNT.value:
        return
    _members(data).remove(member)


def clean_roles(roles: Iterable[str]) -> list[str]:
    """The chosen roles as a valid, deduplicated, sorted list.

    Raises TokenRequestRefusedError on an empty list or a role that does not exist.
    """
    chosen = sorted({str(role) for role in roles if str(role)})
    if not chosen:
        raise TokenRequestRefusedError("Kies minstens een rol.")
    unknown = [role for role in chosen if role not in ROLES]
    if unknown:
        raise TokenRequestRefusedError(f"Onbekende rol: {', '.join(unknown)}.")
    return chosen


def require_an_admin(data: dict[str, Any]) -> None:
    """Refuse a member list in which nobody holds the admin role.

    The ONE reader of that rule: both a per-member role change and the team wizard, which
    writes the whole list at once, pass through here.

    Raises TokenRequestRefusedError when no member with the admin role is left.
    """
    if not any(
        isinstance(member, dict) and Role.ADMIN.value in (member.get("roles") or []) for member in _members(data)
    ):
        raise TokenRequestRefusedError("Een project houdt minstens een lid met de rol admin.")


def set_roles_in_data(data: dict[str, Any], name: str, roles: list[str]) -> dict[str, Any] | None:
    """Set this member's roles in the project data; None when nothing changes.

    Apart from :func:`set_member_roles`, which reads and writes the file: this step only
    touches the data.

    Raises TokenRequestRefusedError when the member is not there, or when the project would
    be left without an admin.
    """
    member = find_member(data, name)
    if member is None:
        raise TokenRequestRefusedError(f"'{name}' is geen lid van dit project.")
    if list(member.get("roles") or []) == roles:
        return None
    previous = member.get("roles")
    member["roles"] = roles
    try:
        require_an_admin(data)
    except TokenRequestRefusedError:
        member["roles"] = previous
        raise
    return data


def require_may_issue(project_name: str, name: str, by: str) -> int:
    """Refuse whoever may not give this member a token, and return the platform maximum.

    An admin does that for a service account of their project; a human does it for
    themselves. A human therefore cannot make a token for someone else: that would be a
    credential another person carries without knowing they have it.

    Apart from :func:`issue_token`, so :func:`rotate_token` can check this rule BEFORE the
    old token goes out. Otherwise a refused rotation would have lost the token.
    """
    require_member(project_name, by)
    target = _member(project_name, name)
    if target is None:
        raise TokenRequestRefusedError(f"'{name}' is geen lid van dit project.")

    if target.type is MemberKind.SERVICE_ACCOUNT:
        require_admin(project_name, by)
        return settings.TOKEN_MAX_DAGEN_SERVICE_ACCOUNT
    if name.lower() != by.lower():
        raise TokenRequestRefusedError("Je kunt alleen een token voor jezelf maken.")
    return settings.TOKEN_MAX_DAGEN_PERSOONLIJK


def require_may_revoke(project_name: str, name: str, by: str) -> None:
    """Refuse whoever may not revoke this member's token.

    An admin revokes every token of their project, a human's included; a human revokes their
    own tokens. Both are members of the project: a platform admin who is not revokes nothing.
    """
    require_member(project_name, by)
    if name.lower() != by.lower():
        require_admin(project_name, by)


def apply_issue_token(data: dict[str, Any], name: str, token_name: str, expires: datetime, hash_hex: str) -> None:
    """Record a new token on this member in *data*; the value itself is never stored."""
    member = find_member(data, name)
    if member is None:
        raise TokenRequestRefusedError(f"'{name}' is geen lid van dit project.")
    tokens = member.setdefault("tokens", [])
    if any(isinstance(t, dict) and t.get("name") == token_name for t in tokens):
        raise TokenRequestRefusedError(f"'{name}' heeft al een token dat '{token_name}' heet.")
    tokens.append({"name": token_name, "expires": expires.isoformat(), "hash": hash_hex})


def apply_revoke_token(data: dict[str, Any], name: str, token_name: str) -> None:
    """Take this token out of the member in *data*; a name that is not there stays absent."""
    member = find_member(data, name)
    if member is None:
        return
    tokens = member.get("tokens") or []
    member["tokens"] = [t for t in tokens if not (isinstance(t, dict) and t.get("name") == token_name)]


def members_overview(project_name: str) -> list[dict[str, Any]]:
    """This project's members with their tokens, for the interface and the API.

    Without hashes: whoever holds a hash can check a guessed token offline.
    """
    project = get_project_store().get(project_name)
    return [
        {
            "naam": member.principal,
            "soort": member.type.value,
            "rollen": list(member.roles),
            "rol_labels": member.rol_labels,
            "tokens": [
                {"naam": t.name, "vervalt": t.expires, "verlopen": is_expired(t.expires)} for t in member.tokens
            ],
        }
        for member in (project.users or [] if project else [])
    ]


__all__ = [
    "DEFAULT_ROLES",
    "NAME_PATTERN",
    "ROLES",
    "TOKEN_PREFIX",
    "TokenRequestRefusedError",
    "apply_add_service_account",
    "apply_issue_token",
    "apply_remove_service_account",
    "apply_revoke_token",
    "clean_roles",
    "hash_of",
    "is_project_admin",
    "members_overview",
    "require_account_name",
    "require_admin",
    "require_an_admin",
    "require_may_issue",
    "require_may_revoke",
    "require_member",
    "require_token_name",
    "set_roles_in_data",
    "token_expiry",
]
