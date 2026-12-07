"""A member or token change as an entrance of the one project-file use case.

Six changes to one list: adding and removing a service account, giving a member other
roles, and issuing, revoking and rotating a token. The rules about who may ask for what and
what a valid name, role or expiry is live in
:mod:`opi.services.api_token_service`; what lives here is the write, with the paths each of
the six may touch.

The weighing is deliberately left out of these writes. ``MEMBER_MANAGE`` and
``TOKEN_MANAGE`` both grant to an admin only, while a member issues and revokes their own
personal token without being one, so reading the demand off the difference would take a
right that the matrix does not have today (RC-530, "niet besloten" on the PR). The route
keeps its own ``@action`` and its always-on step-up, and the service keeps the three rules
the difference cannot express.
"""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from opi.forms.editables.editable import Editable
from opi.forms.editables.engine import EditContext, EditFlow, apply_edit
from opi.manager.project.errors import StepUpRequiredError
from opi.manager.project.update import ALL_GUARDS, EditGuard, ProjectChange, update_project
from opi.manager.project_manager import ProjectManager
from opi.services.api_token_service import (
    TokenRequestRefusedError,
    apply_add_service_account,
    apply_issue_token,
    apply_remove_service_account,
    apply_revoke_token,
    clean_roles,
    require_account_name,
    require_admin,
    require_may_issue,
    require_may_revoke,
    require_token_name,
    set_roles_in_data,
    token_expiry,
)
from opi.services.project_members import new_token

if TYPE_CHECKING:
    from collections.abc import Callable

    from opi.manager.project.edit_authority import EditAuthority

logger = logging.getLogger(__name__)

#: The member list, the only path these six writes may touch.
_MEMBERS = "users"

#: The guards this write runs under. HIDDEN_MEMBERS is off because this entrance OWNS the
#: member list: the guard exists for a form that does not carry the service accounts and
#: token hashes, and putting them back here would undo the very change.
_GUARDS = ALL_GUARDS - {EditGuard.WEIGHING, EditGuard.HIDDEN_MEMBERS}


@dataclass(frozen=True)
class MemberRequest:
    """Who asks for a member change, in which project, and on whose behalf it is weighed."""

    project_name: str
    #: The caller as the member rules know them: the address out of the session.
    by: str
    authority: EditAuthority


async def _write(asker: MemberRequest, apply: Callable[[dict[str, Any]], None], message: str) -> None:
    """Run one member change through the engine and save it.

    *apply* changes the member list in place on the state the save lands on; nothing outside
    ``users`` is written, whatever it touches.
    """
    project_name = asker.project_name

    async def merge(stored: dict[str, Any]) -> dict[str, Any]:
        # A deep copy, like every other entrance: *apply* reaches into a member's token list,
        # and a shallow one would change the state the merge lands on.
        submitted = copy.deepcopy(stored)
        apply(submitted)
        return await apply_edit(
            stored,
            submitted,
            flow=EditFlow(editables=[Editable(yaml_path=_MEMBERS)], writes_hidden_members=True),
            context=EditContext(project_name=project_name),
        )

    change = ProjectChange(project_name=project_name, apply=merge, commit_message=message, guards=_GUARDS)
    project_manager = ProjectManager(project_file_relative_path=f"projects/{project_name}.yaml")
    try:
        await update_project(change, asker.authority, project_manager)
    except StepUpRequiredError as refusal:
        # Both gates read one fact (the route's own step-up and this one), so this cannot
        # fire today. Translated all the same: uncaught it would be a 500 on a route whose
        # callers both know how to show a refusal.
        raise TokenRequestRefusedError(str(refusal)) from refusal
    finally:
        await project_manager.close()


async def add_service_account(asker: MemberRequest, *, name: str, roles: list[str]) -> None:
    """Put a service account in this project's member list."""
    require_admin(asker.project_name, asker.by)
    require_account_name(name)
    chosen = clean_roles(roles)

    await _write(
        asker, lambda data: apply_add_service_account(data, name, chosen), f"Service account '{name}' toegevoegd"
    )


async def remove_service_account(asker: MemberRequest, *, name: str) -> None:
    """Take a service account out of the member list. Its tokens go with it."""
    require_admin(asker.project_name, asker.by)

    await _write(asker, lambda data: apply_remove_service_account(data, name), f"Service account '{name}' verwijderd")


async def set_member_roles(asker: MemberRequest, *, name: str, roles: list[str]) -> None:
    """Give a member other roles. Its tokens follow those roles at once.

    The ONE write path for roles: the Team card, the API route and the team wizard all pass
    through here, so the three cannot drift apart on what a valid role is or on the rule that
    an admin has to be left.
    """
    require_admin(asker.project_name, asker.by)
    chosen = clean_roles(roles)

    def apply(data: dict[str, Any]) -> None:
        set_roles_in_data(data, name, chosen)

    await _write(asker, apply, f"Rollen van '{name}' zijn nu {chosen}")


async def issue_token(asker: MemberRequest, *, name: str, token_name: str, days: int) -> str:
    """Issue a token to the member ``name``. The value comes from here once and never again."""
    token_name = require_token_name(token_name)
    maximum = require_may_issue(asker.project_name, name, asker.by)
    expires = token_expiry(days, maximum)
    value, hash_hex = new_token()

    await _write(
        asker,
        lambda data: apply_issue_token(data, name, token_name, expires, hash_hex),
        f"Token '{token_name}' uitgegeven aan '{name}'",
    )
    logger.info(
        "Token '%s' uitgegeven aan '%s' in project '%s' door '%s'", token_name, name, asker.project_name, asker.by
    )
    return value


async def revoke_token(asker: MemberRequest, *, name: str, token_name: str) -> None:
    """Revoke a token by taking it out of the project file.

    Revoking is a commit, and so visible in the history.
    """
    require_may_revoke(asker.project_name, name, asker.by)

    await _write(
        asker,
        lambda data: apply_revoke_token(data, name, token_name),
        f"Token '{token_name}' van '{name}' ingetrokken",
    )
    logger.info("Token '%s' van '%s' ingetrokken door '%s'", token_name, name, asker.by)


async def rotate_token(asker: MemberRequest, *, name: str, token_name: str, days: int) -> str:
    """Revoke this token and issue a new one under the same name.

    Issuing is checked FIRST: revoking is allowed to an admin for EVERY member and issuing
    only for a service account, so without that check an admin rotating a colleague's token
    lost it on a response that said nothing had happened.
    """
    require_may_issue(asker.project_name, name, asker.by)
    require_token_name(token_name)
    await revoke_token(asker, name=name, token_name=token_name)
    return await issue_token(asker, name=name, token_name=token_name, days=days)
