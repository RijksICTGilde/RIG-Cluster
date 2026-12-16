"""The one use case behind every write of a whole project file from the portal.

The wizard, the three modal routes and the approval route each merge their own form data
into the project. From the merge on it is one change: guard what no form may set, weigh
what the change asks of the caller, save through the store, and name the deployments the
result has to reach. Every entrance asks for that here, so none of them can answer the
same request differently.
"""

from __future__ import annotations

import copy
import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, NamedTuple

from opi.forms.wizard.members import restore_hidden_members
from opi.manager.project.errors import StepUpRequiredError
from opi.manager.project.weighing import Weighed, required_actions
from opi.services.approvals import ensure_approval_requests
from opi.services.notifications import record_approval_notifications
from opi.services.project_environment import environment_markings, log_production_downgrades
from opi.services.project_lists import entries_by_name
from opi.services.project_store import ConflictError, get_project_store
from opi.services.project_utils import deployments_touched
from opi.services.services import ServiceAdapter
from opi.services.step_up import log_step_up_refusal, save_requires_step_up

if TYPE_CHECKING:
    from opi.core.actor import Actor
    from opi.manager.project.edit_authority import EditAuthority
    from opi.manager.project_manager import ProjectManager

logger = logging.getLogger(__name__)

#: An entrance's merge, run on the project as it stands in git at save time. Sync or async,
#: so a merge that awaits its hooks and one that does not both fit.
type ApplyChange = Callable[[dict[str, Any]], dict[str, Any] | Awaitable[dict[str, Any]]]

#: A commit message, or a callable asked for it after the merge so it can name what the
#: merge actually wrote. The store takes the same two shapes.
type CommitMessage = str | Callable[[], str]


class EditGuard(StrEnum):
    """One guard or normalization a project edit can be held to."""

    #: Put back every service-config field the platform owns and no form may set.
    PLATFORM_FIELDS = "platform-fields"
    #: Put back the service accounts and token hashes the team form does not carry.
    HIDDEN_MEMBERS = "hidden-members"
    #: Record an approval request for everything the result asks for and has not been granted.
    APPROVAL_REQUESTS = "approval-requests"
    #: Weigh every action the change asks for, read off the areas it moved.
    WEIGHING = "weighing"
    #: Demand a fresh second factor for a change that touches production.
    STEP_UP = "step-up"


ALL_GUARDS: frozenset[EditGuard] = frozenset(EditGuard)


@dataclass(frozen=True)
class ProjectChange:
    """One write of a whole project file, whichever entrance asked for it."""

    project_name: str
    apply: ApplyChange
    commit_message: CommitMessage
    guards: frozenset[EditGuard] = ALL_GUARDS
    base_version: str | None = None
    """The version the entrance opened the project at, if it kept one.

    The merge then lands on that version instead of on a fresh read, so the store sees a
    change that arrived in between as a concurrent write and merges it in rather than letting
    this edit publish over it. None is the old behaviour: last read wins.
    """
    from_snapshot: bool = False
    """Whether this change was built from a snapshot the entrance took when it opened.

    Only such an entrance can roll back a change that landed since, so only there is a
    missing ``base_version`` worth a warning. A member edit, a project edit and the release
    route build their change inside ``apply`` and carry none. The approval route does carry
    one, but keeps no version yet, so it stays silent until it does.
    """

    def message(self) -> str:
        """The commit message, asked after the merge ran."""
        return self.commit_message() if callable(self.commit_message) else self.commit_message


@dataclass(frozen=True)
class ProjectUpdateResult:
    """What the write produced: the saved file, and which deployments have to follow.

    ``rollout_deployments`` None means project-wide, a list narrows the round, and an empty
    list means no deployment needs anything. It is read off the difference and not handed
    in: none of the entrances knows what its own merge touched.
    """

    after: dict[str, Any]
    changed: bool
    rollout_deployments: list[str] | None

    @property
    def needs_rollout(self) -> bool:
        """Whether this write leaves the cluster something to do."""
        return self.changed and self.rollout_deployments != []


async def update_project(
    change: ProjectChange, authority: EditAuthority, project_manager: ProjectManager
) -> ProjectUpdateResult:
    """Merge ``change`` into the project and save the result.

    The merge lands on the version the entrance opened (``base_version``), or on a fresh read
    when it kept none. Either way that same version is the compare-and-swap base of the save,
    so a change that arrived in between is merged by the store instead of overwritten. What
    the caller needs for it is weighed on the current state as well, see :func:`_weigh`.

    An approver's verdict goes through :func:`record_approval_decision` instead; this write
    may not set an approval status.

    Raises:
        StepUpRequiredError: when the change touches production without a fresh second factor.
        ProjectSchemaError, ProjectIntegrityError, ConflictError: raised by the save.
        HTTPException: raised by ``authority`` when the caller's roles fall short.
    """
    before, after = await _merge_and_weigh(change, authority, project_manager)
    # Explicitly, because ``before`` is no longer what the manager read: with a base version
    # it is that version, and only passing it makes the save a compare-and-swap against it.
    base = before if change.base_version is not None else None
    await project_manager.save_and_commit_project(after, change.message(), base=base)
    return _finish(change, authority, before, after)


async def create_project_file(project_name: str, project_data: dict[str, Any], *, actor: Actor) -> None:
    """Write the FIRST version of a project file: the one write that has no before.

    The engine's merge has nothing to land on and the weighing has no difference to read, so
    a create is its own use case next to :func:`update_project`. What the store adds is the
    part that matters: it refuses a name that is already in use, under its own lock and
    re-checked on every push retry, so a concurrent create cannot overwrite another tenant.

    Raises:
        ProjectExistsError: when a project of this name is already there.
        ProjectSchemaError, ProjectIntegrityError: raised by the validation in the store.
    """
    await get_project_store().create(project_name, project_data, message=f"Create project {project_name}", actor=actor)


async def record_approval_decision(
    change: ProjectChange, authority: EditAuthority, project_manager: ProjectManager
) -> ProjectUpdateResult:
    """Save ``change`` as an approver's verdict: the one write that may set a status.

    Only the approval route may ask for this; every other entrance uses
    :func:`update_project`. The ``approval_decision=True`` below is the single marked save
    in the application, and ``validate_approval_decisions`` in the store is what makes it
    the only one that can set ``approved`` or ``denied``.
    """
    before, after = await _merge_and_weigh(change, authority, project_manager)
    await project_manager.save_and_commit_project(after, change.message(), approval_decision=True)
    # After the commit, not in its transaction: the verdict lives in git. A missed
    # notification is less bad than one about a decision that was never saved.
    await record_approval_notifications(change.project_name, before, after)
    return _finish(change, authority, before, after)


async def _merge_and_weigh(
    change: ProjectChange, authority: EditAuthority, project_manager: ProjectManager
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The read, the entrance's merge, the guards and the weighing. Returns (before, after)."""
    before = await _read_base(change, project_manager)
    stored = copy.deepcopy(before)

    applied = change.apply(stored)
    after = await applied if inspect.isawaitable(applied) else applied

    if EditGuard.PLATFORM_FIELDS in change.guards:
        ServiceAdapter.enforce_platform_managed_fields(after, before)
    if EditGuard.HIDDEN_MEMBERS in change.guards:
        restore_hidden_members(after, before)

    # Weighed on what the ENTRANCE did, so before the approval requests are recorded: a
    # request is the platform's own bookkeeping and asks nothing of the caller. Recording it
    # first made a subdomain on request read as "a service was selected" (``service.add``),
    # which refused a pipeline token its own deployment's web address.
    _weigh(change, authority, _EditStates(before, after, await _read_current(change, project_manager)))

    if EditGuard.APPROVAL_REQUESTS in change.guards:
        ensure_approval_requests(after)
    return before, after


async def _read_base(change: ProjectChange, project_manager: ProjectManager) -> dict[str, Any]:
    """The version this change is applied to, and saved against.

    Raises:
        ConflictError: when the entrance's version is no longer readable. Fails closed: a
            fresh read instead would silently revert whatever landed since.
    """
    if change.base_version is None:
        if change.from_snapshot:
            logger.warning(
                "Edit of project %s was built from a snapshot but carries no base version, so a change "
                "made since it started would be overwritten; this session was opened before the version "
                "travelled along",
                change.project_name,
            )
        return await project_manager.get_contents()

    base = await get_project_store().read_version(change.base_version)
    if base is None:
        raise ConflictError(
            "De versie waarmee je begon te bewerken is niet meer te vinden. Je wijziging is niet "
            "opgeslagen. Herlaad de pagina en doe je wijziging opnieuw."
        )
    return base


async def _read_current(change: ProjectChange, project_manager: ProjectManager) -> dict[str, Any] | None:
    """The project as it stands NOW, when that can differ from the base this change landed on.

    None for a change applied to a fresh read: base and current are the same state then, and
    weighing twice would weigh the same thing twice. Read without recording a base, because
    the save compares against the entrance's version and not against this one.
    """
    if change.base_version is None:
        return None
    return await project_manager.get_contents(record_base=False)


def _finish(
    change: ProjectChange, authority: EditAuthority, before: dict[str, Any], after: dict[str, Any]
) -> ProjectUpdateResult:
    """Report the downgrade this save made, and what the cluster still has to do."""
    log_production_downgrades(
        environment_markings(before),
        environment_markings(after),
        project_name=change.project_name,
        actor=authority.actor,
    )
    return ProjectUpdateResult(
        after=after,
        changed=after != before,
        rollout_deployments=deployments_touched(before, after),
    )


class _EditStates(NamedTuple):
    """The states a weighing compares: the base the edit landed on, the result it produces,
    and the file as it stands now (None when the base was itself a fresh read)."""

    before: dict[str, Any]
    after: dict[str, Any]
    current: dict[str, Any] | None


def _weighing_states(
    weighed: Weighed, after: dict[str, Any], current: dict[str, Any] | None
) -> tuple[dict[str, Any], ...]:
    """The states this action is weighed on: its own result, plus ``current`` when that state
    holds the target the action is narrowed to.

    A target ``current`` does not have weighs as the strictest in the project there
    (:func:`~opi.services.project_roles.build_resource`), so weighing an ADDED deployment on
    it would refuse it over a marking it does not carry.
    """
    if current is None:
        return (after,)
    for key, name in (("deployments", weighed.deployment), ("components", weighed.component)):
        if name and name not in entries_by_name(current.get(key)):
            return (after,)
    return (after, current)


def _weigh(change: ProjectChange, authority: EditAuthority, states: _EditStates) -> None:
    """Weigh everything the change asks of the caller, before anything is written.

    What it asks comes from the difference, not from what the entrance says it is doing:
    :func:`~opi.manager.project.weighing.required_actions` names the action of every area
    that moved. A refusal here leaves nothing behind.

    An edit built on an older version is weighed on its own result AND on ``current``
    (see :func:`_weighing_states`), and the strictest outcome wins. Another writer can have
    put the target on production since the session opened, and the three-way merge keeps that
    marking, so the result would otherwise land in production without a single gate having
    seen it as such.
    """
    before, after, current = states
    if EditGuard.WEIGHING in change.guards:
        for weighed in required_actions(before, after):
            for project_data in _weighing_states(weighed, after, current):
                authority.require(
                    weighed.action,
                    deployment=weighed.deployment,
                    component=weighed.component,
                    project_data=project_data,
                )

    if EditGuard.STEP_UP not in change.guards:
        return
    demand = save_requires_step_up(before, after, current=current)
    if demand is None or authority.step_up_is_fresh():
        return
    raise StepUpRequiredError(
        demand,
        log_step_up_refusal(
            demand.phrase, project_name=change.project_name, actor=authority.actor, target=demand.target or None
        ),
    )
