"""The way into the one engine behind every project-file change.

A route turns its input into a field map, names the editables it may write, and hands both
to :func:`edit_project_file`. From there on it is one road: the field validators, the
enforcers, the merge with its write set, the weighing of what the change asks of the caller,
the save, and the rollout scope.

The route keeps only two jobs: the translation of its own input, and the translation of the
outcome or the refusal into its own answer. A portal route that renders its own refusal and
holds the authority of a session takes :func:`run_entrance`, the same road without the API's
answer.
"""

from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from opi.core.actor import get_actor
from opi.forms.editables.engine import EditContext, apply_edit, build_submission, convert_fields
from opi.forms.editables.engine import enforce_rules as run_enforcers
from opi.forms.editables.engine import validate_fields as validate_field_map
from opi.forms.wizard.members import MemberListRefusedError
from opi.http.auth.endpoint_util import require_api_action
from opi.http.auth.otp_step_up import StepUpRequired, verify_api_step_up
from opi.http.task_helpers import get_task_service
from opi.manager.project.errors import CONFLICT_MESSAGE, StepUpRequiredError
from opi.manager.project.update import CommitMessage, ProjectChange, update_project
from opi.manager.project_manager import ProjectManager
from opi.services.project_schema import ProjectIntegrityError, ProjectSchemaError
from opi.services.project_store import ConflictError
from opi.services.tasks.async_task_service import TaskType

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from fastapi import Request

    from opi.core.authz.actions import Action
    from opi.forms.editables.editable import Editable, EditableEnforcer
    from opi.forms.editables.engine import EditFlow
    from opi.manager.project.edit_authority import EditAuthority
    from opi.manager.project.update import ProjectUpdateResult

logger = logging.getLogger(__name__)

#: What a caller is told while this project is on its way out. The project file is still
#: there until the deletion commits it away, so without this the change is accepted and
#: evaporates, and its rollout task fails on a file that is gone.
DELETING_MESSAGE = (
    "Dit project wordt op dit moment verwijderd, dus je wijziging is niet aangenomen. "
    "Wacht tot de verwijdering klaar is."
)


@dataclass(frozen=True)
class ApiAuthority:
    """The API caller as the authority a project edit weighs its change against.

    The counterpart of :class:`~opi.http.auth.request_authority.RequestAuthority` for a
    member token, a service account, an SSO bearer or the project key. The principal was
    recognised by the route's own key check and sits on the request, so the weighing here
    cannot land on a different caller than the route gate did.
    """

    request: Request
    project_name: str

    def require(
        self,
        action: Action,
        *,
        deployment: str | None = None,
        component: str | None = None,
        project_data: dict[str, Any] | None = None,
    ) -> None:
        require_api_action(
            self.request,
            self.project_name,
            action,
            deployment=deployment,
            component=component,
            project_data=project_data,
        )

    def step_up_is_fresh(self) -> bool:
        """Whether this credential showed a second factor recently enough.

        Set by the key check from :class:`~opi.services.api_step_up.ApiStepUpService` for a
        personal token; a service account and the project key never have one.
        """
        return bool(getattr(self.request.state, "step_up_fresh", False))

    @property
    def actor(self) -> str:
        return str(get_actor())


def _refuse(field_errors: dict[str, list[str]], errors: list[str]) -> None:
    """Answer 422 in the shape of features/api-editable-validation.md."""
    detail: dict[str, Any] = {}
    if field_errors:
        detail["field_errors"] = field_errors
    if errors:
        detail["errors"] = errors
    logger.info("API edit refused: %s", detail)
    raise HTTPException(status_code=422, detail=detail)


def portal_save_refusal(refusal: ProjectSchemaError | ProjectIntegrityError | ConflictError) -> HTTPException:
    """What a portal route answers when the schema or another writer turned the save down.

    The status codes of :func:`edit_project_file`, with the plain detail a portal route
    renders instead of the ``errors`` shape the API answers with.
    """
    if isinstance(refusal, ConflictError):
        return HTTPException(status_code=409, detail=CONFLICT_MESSAGE)
    return HTTPException(status_code=422, detail=str(refusal))


@dataclass(frozen=True)
class ApiEntrance:
    """One mutating API route as a declaration, built for this request.

    *fields* maps the body field names onto the editables that judge and convert them, and
    *flow* says which paths of the project file this route may write. Both are the shared
    editables, not a copy: the same field is judged by one rule whichever entrance writes it.
    """

    fields: dict[str, Editable]
    flow: EditFlow
    commit_message: CommitMessage
    enforcers: tuple[EditableEnforcer, ...] = ()
    context: dict[str, Any] | None = None
    #: Builds the submission out of the stored project and the converted values, for a route
    #: whose change depends on what is there (adding one entry to a list it does not resend).
    #: It runs on the FRESH read, the same state the merge lands on, and may refuse the
    #: change. Without one the values go to their own ``yaml_path``.
    submission: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any] | Awaitable[dict[str, Any]]] | None = None


async def run_entrance(
    project_name: str,
    entrance: ApiEntrance,
    values: dict[str, Any],
    authority: EditAuthority,
) -> ProjectUpdateResult:
    """Merge and save one entrance's change, weighed against *authority*.

    The engine half of :func:`edit_project_file`, without a request and without an answer:
    a portal route that already holds its own authority and renders its own refusal uses
    this one. *values* is already validated and holds the body as a field map.

    Raises:
        StepUpRequiredError: when the change needs a fresh second factor.
        ProjectSchemaError, ProjectIntegrityError, ConflictError: raised by the save.
    """
    converted = convert_fields(values, entrance.fields, context_data=entrance.context)

    async def apply(stored: dict[str, Any]) -> dict[str, Any]:
        if entrance.submission is None:
            submission = build_submission(converted, entrance.fields)
        else:
            built = entrance.submission(stored, converted)
            submission = await built if inspect.isawaitable(built) else built
        return await apply_edit(
            stored,
            submission,
            flow=entrance.flow,
            context=EditContext(project_name=project_name),
        )

    change = ProjectChange(project_name=project_name, apply=apply, commit_message=entrance.commit_message)
    project_manager = ProjectManager(project_file_relative_path=f"projects/{project_name}.yaml")
    try:
        return await update_project(change, authority, project_manager)
    finally:
        await project_manager.close()


async def edit_project_file(
    request: Request,
    project_name: str,
    entrance: ApiEntrance,
    values: dict[str, Any],
) -> ProjectUpdateResult:
    """Validate, merge and save one API change, weighed like every other change.

    *values* is the body as a field map keyed on the names in ``entrance.fields``; a field
    the body leaves out is unchanged, and nothing outside the flow's write set is written.

    Raises:
        HTTPException: 422 when a field or an enforcer refuses the input, 403 when the
            caller's rights fall short or the change needs a fresh second factor, 409 while
            a deletion of this project is open.
        ProjectSchemaError, ProjectIntegrityError, ConflictError: raised by the save.
    """
    if await _is_being_deleted(request, project_name):
        logger.info("API edit of %s refused: a project deletion is open", project_name)
        raise HTTPException(status_code=409, detail=DELETING_MESSAGE)

    field_errors = validate_field_map(values, entrance.fields)
    rule_errors = await run_enforcers(values, list(entrance.enforcers), entrance.context) if entrance.enforcers else []
    if field_errors or rule_errors:
        _refuse(field_errors, rule_errors)

    try:
        return await run_entrance(project_name, entrance, values, ApiAuthority(request, project_name))
    except MemberListRefusedError as exc:
        raise HTTPException(status_code=422, detail={"errors": [str(exc)]}) from exc
    except StepUpRequiredError as refusal:
        raise await _step_up_refusal(request, project_name, refusal) from refusal
    except (ProjectSchemaError, ProjectIntegrityError) as exc:
        raise HTTPException(status_code=422, detail={"errors": [str(exc)]}) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=CONFLICT_MESSAGE) from exc


async def _is_being_deleted(request: Request, project_name: str) -> bool:
    """Whether a deletion of this whole project is queued or running.

    A delete task carries no deployment, so its scope is project-wide and every task of the
    project waits for it, this change's rollout included.
    """
    return await get_task_service(request).has_open_task(TaskType.DELETE_PROJECT.value, project_name)


async def _step_up_refusal(request: Request, project_name: str, refusal: StepUpRequiredError) -> Exception:
    """The refusal of a change that touches production, as the API's step-up problem detail.

    The same answer a route gate gives, so a client reads one shape whether the demand came
    from the route or from the difference the change makes.
    """
    problem = await verify_api_step_up(
        request, project_name=project_name, action=refusal.demand.action, target=refusal.demand.target
    )
    if problem is None:  # pragma: no cover - the factor was not fresh, or this would not raise
        return HTTPException(status_code=403, detail=str(refusal))
    return StepUpRequired(problem)
