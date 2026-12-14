"""An action in production asks for a fresh step-up (RC-332).

So does every mutating administration route, whatever the environment: an action of
platform administration touches the whole cluster. So does a token or a membership:
whoever gets or keeps a credential has lasting access to a project, outside production
too. And so do the environment variables of a component, which can hold secrets.

This is WHEN an action asks for one, and whether there is a fresh one. How the portal asks
for it is in ``opi/web/router_step_up.py``; how an action imposes it is in
:func:`opi.http.auth.auth_decorators.requires_step_up`.

The window does not slide along: an action READS the stamp and never sets it again, so the
window after the code really lasts as long as configured.
"""

from __future__ import annotations

import logging
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any, NamedTuple

from opi.core.config import settings
from opi.services.component_values import OWNED_PROPERTY_KEYS
from opi.services.members import member_list_changed
from opi.services.project_environment import (
    Omgeving,
    effective_environment,
    environment_markings,
)
from opi.services.project_lists import entries_by_name

if TYPE_CHECKING:
    from collections.abc import Mapping

    from starlette.requests import Request

    from opi.services.user_service import UserService

logger = logging.getLogger(__name__)

#: How long a step-up covers a following action.
STEP_UP_WINDOW = timedelta(minutes=settings.STEP_UP_WINDOW_MINUTES)

#: The session key holding the moment of the last successful step-up.
STEP_UP_SESSION_KEY = "step_up_at"

#: Whether caller has a fresh step-up. Service-layer has no request. Default False
#: prevents accidental admin rights for workers or forgotten entry points.
step_up_fresh: ContextVar[bool] = ContextVar("step_up_fresh", default=False)


class StepUpKind(StrEnum):
    """What the action is about, and with that how "in production" is read."""

    DEPLOYMENT = "deployment"
    COMPONENT = "component"
    ENVIRONMENT = "environment"


class StepUpAction(StrEnum):
    """Which action asks for a step-up, as a client reads it.

    The value travels as ``action`` in the problem detail of the API, and is with that the
    only part of the refusal a client may steer on. Next to it hang the two texts that
    belong to the action, so a route says only one thing about it.
    """

    PROJECT_DELETE = "project-delete"
    DEPLOYMENT_DELETE = "deployment-delete"
    DEPLOYMENT_RESTART = "deployment-restart"
    COMPONENT_DELETE = "component-delete"
    MARKING_SET = "marking-set"
    CLEANUP_START = "cleanup-start"
    RECONCILIATION_START = "reconciliation-start"
    MARKING_REVOKE = "marking-revoke"
    ORPHANS_CONFIRM = "orphans-confirm"
    PROJECTS_RELOAD = "projects-reload"
    PROJECTS_REPROCESS_ALL = "projects-reprocess-all"
    PROJECT_KEY_REPLACE = "project-key-replace"
    TOKEN_ISSUE = "token-issue"  # noqa: S105  # the name of an action, not a secret
    TOKEN_ROTATE = "token-rotate"  # noqa: S105  # the name of an action, not a secret
    TOKEN_REVOKE = "token-revoke"  # noqa: S105  # the name of an action, not a secret
    ROLE_CHANGE = "role-change"
    SERVICE_ACCOUNT_ADD = "service-account-add"
    SERVICE_ACCOUNT_REMOVE = "service-account-remove"
    ENV_VARS_MANAGE = "env-vars-manage"
    DB_CONSOLE_WRITE = "db-console-write"
    USER_CREATE = "user-create"
    USER_EDIT = "user-edit"
    USER_SESSIONS_REVOKE = "user-sessions-revoke"
    USER_DELETE = "user-delete"
    USER_OTP_RESET = "user-otp-reset"
    SSO_OUTAGE_SET = "sso-outage-set"
    ELEVATE = "elevate"

    @property
    def phrase(self) -> str:
        """The action as a Dutch "te"-infinitive, for the dialog and the log."""
        return _PHRASE[self]

    def reason(self, target: str, *, project: str = "") -> str:
        """Why THIS call asks for a step-up, for the problem detail."""
        return _REASON[self].format(doelwit=target, project=project)


_PHRASE = {
    StepUpAction.PROJECT_DELETE: "dit project te verwijderen",
    StepUpAction.DEPLOYMENT_DELETE: "deze deployment te verwijderen",
    StepUpAction.DEPLOYMENT_RESTART: "deze deployment te herstarten",
    StepUpAction.COMPONENT_DELETE: "dit component te verwijderen",
    StepUpAction.MARKING_SET: "de OTAP-markering te zetten of te verlagen",
    StepUpAction.CLEANUP_START: "de opruiming te starten",
    StepUpAction.RECONCILIATION_START: "een reconciliatie te starten",
    StepUpAction.MARKING_REVOKE: "deze verwijdermarkering in te trekken",
    StepUpAction.ORPHANS_CONFIRM: "deze wezen te bevestigen",
    StepUpAction.PROJECTS_RELOAD: "de projects-repo nu in te lezen",
    StepUpAction.PROJECTS_REPROCESS_ALL: "elk project opnieuw te laten verwerken",
    StepUpAction.PROJECT_KEY_REPLACE: "de projectsleutel te vervangen",
    StepUpAction.TOKEN_ISSUE: "een token uit te geven",
    StepUpAction.TOKEN_ROTATE: "dit token te roteren",
    StepUpAction.TOKEN_REVOKE: "dit token in te trekken",
    StepUpAction.ROLE_CHANGE: "de leden of hun rollen te wijzigen",
    StepUpAction.SERVICE_ACCOUNT_ADD: "een service account toe te voegen",
    StepUpAction.SERVICE_ACCOUNT_REMOVE: "dit service account te verwijderen",
    StepUpAction.ENV_VARS_MANAGE: "de omgevingsvariabelen van dit component te zien en te wijzigen",
    StepUpAction.DB_CONSOLE_WRITE: "een databaseconsole te openen die schrijft",
    StepUpAction.USER_CREATE: "een gebruiker aan het portaal toe te voegen",
    StepUpAction.USER_EDIT: "deze gebruiker te wijzigen",
    StepUpAction.USER_SESSIONS_REVOKE: "de sessies van deze gebruiker te beëindigen",
    StepUpAction.USER_DELETE: "deze gebruiker te verwijderen",
    StepUpAction.USER_OTP_RESET: "de 2-factor van deze gebruiker leeg te maken",
    StepUpAction.SSO_OUTAGE_SET: "de storingsstand van SSO Rijk om te zetten",
    StepUpAction.ELEVATE: "verhoogde rechten te activeren",
}

_REASON = {
    StepUpAction.PROJECT_DELETE: "het project '{doelwit}' heeft een deployment op productie",
    StepUpAction.DEPLOYMENT_DELETE: "de deployment '{doelwit}' staat op productie",
    StepUpAction.DEPLOYMENT_RESTART: (
        "de deployment '{doelwit}' staat op productie, en een herstart onderbreekt de applicatie even"
    ),
    StepUpAction.COMPONENT_DELETE: "het component '{doelwit}' wordt gebruikt door een deployment op productie",
    StepUpAction.MARKING_SET: (
        "de markering van een deployment in '{doelwit}' verandert, en wie hem kan verlagen omzeilt elke productieregel"
    ),
    StepUpAction.CLEANUP_START: "de opruiming verwijdert resources van '{doelwit}' waarvan de genadeperiode voorbij is",
    StepUpAction.RECONCILIATION_START: "een reconciliatie over het hele platform kan resources verwijderen",
    StepUpAction.MARKING_REVOKE: "de markering '{doelwit}' vervalt, en de geplande verwijdering ermee",
    StepUpAction.ORPHANS_CONFIRM: "bevestigde wezen worden na de genadeperiode van het platform verwijderd",
    StepUpAction.PROJECTS_RELOAD: "het inlezen vervangt de projectstore van dit cluster",
    StepUpAction.PROJECTS_REPROCESS_ALL: (
        "elk project van dit cluster krijgt nieuwe manifests, en een wissel van routing-API "
        "vervangt daarmee de publicatie van elke deployment"
    ),
    StepUpAction.PROJECT_KEY_REPLACE: (
        "de sleutel van '{doelwit}' wordt vervangen en elke versleutelde waarde opnieuw versleuteld"
    ),
    StepUpAction.TOKEN_ISSUE: "'{doelwit}' krijgt een bewijsmiddel voor project '{project}'",
    StepUpAction.TOKEN_ROTATE: "het token van '{doelwit}' in project '{project}' krijgt een nieuwe waarde",
    StepUpAction.TOKEN_REVOKE: "een token van '{doelwit}' in project '{project}' werkt daarna niet meer",
    StepUpAction.ROLE_CHANGE: "de rol van '{doelwit}' in project '{project}' bepaalt wat zijn tokens mogen",
    StepUpAction.SERVICE_ACCOUNT_ADD: ("er komt een lid bij in project '{project}', en dat lid kan een token dragen"),
    StepUpAction.SERVICE_ACCOUNT_REMOVE: "'{doelwit}' en al zijn tokens gaan uit project '{project}'",
    StepUpAction.ENV_VARS_MANAGE: (
        "de omgevingsvariabelen van '{doelwit}' in project '{project}' kunnen geheimen bevatten"
    ),
    StepUpAction.DB_CONSOLE_WRITE: (
        "de deployment '{doelwit}' staat op productie, en een console die schrijft wijzigt de gegevens van de applicatie"
    ),
    StepUpAction.USER_CREATE: "een nieuwe gebruiker kan op het portaal inloggen",
    StepUpAction.USER_EDIT: "het adres van een gebruiker bepaalt wie er met zijn account inlogt",
    StepUpAction.USER_SESSIONS_REVOKE: "de gebruiker moet daarna opnieuw inloggen",
    StepUpAction.USER_DELETE: "de gebruiker kan daarna niet meer op het portaal inloggen",
    StepUpAction.USER_OTP_RESET: "wie de 2-factor van een ander leegmaakt zet zijn tweede slot open",
    StepUpAction.SSO_OUTAGE_SET: "de inlogweg van het hele platform verandert",
    StepUpAction.ELEVATE: "verhoogde rechten openen platformbeheer en alle projecten voor '{doelwit}'",
}


def _deployments(project_data: dict[str, Any]) -> list[dict[str, Any]]:
    return [d for d in project_data.get("deployments") or [] if isinstance(d, dict)]


def deployment_by_name(project_data: dict[str, Any], name: str) -> dict[str, Any] | None:
    return next((d for d in _deployments(project_data) if d.get("name") == name), None)


def _uses_component(deployment: dict[str, Any], component_name: str) -> bool:
    return any(isinstance(c, dict) and c.get("reference") == component_name for c in deployment.get("components") or [])


def production_marking_change(before: dict[str, Omgeving], after: dict[str, Omgeving]) -> bool:
    """Whether this save puts a deployment ON or OFF ``productie``.

    Only that transition is "setting the marking" (``environment.set``): whoever takes a
    deployment off production sidesteps every production rule with one click, and whoever
    puts it on decides where those rules hold. A NEW deployment that lands on production
    straight away counts.

    A transition between the other stages (ontwikkeling, test, acceptatie) deliberately
    does not: that is writing a deployment, and the rule for that already weighs it. So a
    developer or a pipeline with ``developer-ci`` can move a deployment from test to
    acceptatie. A deployment that DISAPPEARS does not fall under it either: deleting has a
    rule of its own, with a text of its own.
    """
    for name, after_value in after.items():
        before_value = before.get(name)
        if before_value is not after_value and Omgeving.PRODUCTIE in (before_value, after_value):
            return True
    return False


def requires_production_step_up(
    kind: StepUpKind,
    project_data: dict[str, Any],
    target: str | None = None,
    change: tuple[dict[str, Omgeving], dict[str, Omgeving]] | None = None,
) -> bool:
    """Whether this action asks for a fresh step-up.

    ``target`` is the name of the deployment or the component; ``change`` is the markings
    before and after, and is filled only for :attr:`StepUpKind.ENVIRONMENT`.
    """
    match kind:
        case StepUpKind.DEPLOYMENT:
            deployment = deployment_by_name(project_data, target or "")
            return deployment is not None and effective_environment(deployment) is Omgeving.PRODUCTIE
        case StepUpKind.COMPONENT:
            return any(
                effective_environment(d) is Omgeving.PRODUCTIE
                for d in _deployments(project_data)
                if _uses_component(d, target or "")
            )
        case StepUpKind.ENVIRONMENT:
            return change is not None and production_marking_change(*change)


def log_step_up_refusal(
    action_phrase: str,
    *,
    project_name: str,
    actor: str = "",
    target: str | None = None,
) -> str:
    """Log a refused action and return the user-facing text.

    Without *actor* the log names no person; the audit row carries the actor."""
    logger.warning(
        "Geweigerd, geen verse step-up om %s: doel '%s', project '%s'%s",
        action_phrase,
        target or project_name,
        project_name,
        f", door {actor}" if actor else "",
    )
    return f"Om {action_phrase} is een verse code uit je 2-factor nodig."


def record_step_up(request: Request) -> None:
    """Record that this user just gave a valid code."""
    request.session[STEP_UP_SESSION_KEY] = datetime.now(UTC).isoformat()


def step_up_until(request: Request) -> datetime | None:
    """The moment the fresh step-up in the session expires, or None when there is none.

    No session is no step-up: on an ``/api/`` path the session middleware does not run, and
    Starlette raises an AssertionError on ``request.session`` there. The authorization
    system reads this function as well, and it does so on both paths.
    """
    try:
        session = request.session
    except AssertionError, AttributeError:
        return None
    return session_step_up_until(session)


def session_step_up_until(session: Mapping[str, Any]) -> datetime | None:
    """:func:`step_up_until` for a caller holding only the session, such as a WebSocket."""
    stamp = session.get(STEP_UP_SESSION_KEY)
    if not isinstance(stamp, str):
        return None
    try:
        until = datetime.fromisoformat(stamp) + STEP_UP_WINDOW
    except ValueError:
        logger.warning("Onleesbare step-up-stempel in de sessie, genegeerd")
        return None
    return until if datetime.now(UTC) < until else None


def has_fresh_step_up(request: Request) -> bool:
    """Whether the session holds a step-up from less than :data:`STEP_UP_WINDOW` ago."""
    return step_up_until(request) is not None


def clear_step_up(request: Request) -> None:
    """End the step-up in this session, before its window runs out."""
    request.session.pop(STEP_UP_SESSION_KEY, None)


def is_elevated_admin(users: UserService, email: str) -> bool:
    """Whether this caller may use platform admin rights right now.

    A platform admin without a fresh step-up is an ordinary user who sees their own
    projects. ``UserService.is_platform_admin`` only says who MAY elevate.
    """
    return step_up_fresh.get() and users.is_platform_admin(email)


def _names(items: Any) -> set[str]:  # noqa: ANN401  # a project-file value
    return {str(i["name"]) for i in items or [] if isinstance(i, dict) and i.get("name")}


class StepUpDemand(NamedTuple):
    """What a save asks a second factor for: the action, its phrase, and what it works on.

    The phrase travels to the portal's dialog, the action and the target to the problem
    detail of the API, so both entrances say the same thing about the same save.
    """

    action: StepUpAction
    phrase: str
    target: str = ""


def save_requires_step_up(
    before: dict[str, Any], after: dict[str, Any], *, current: dict[str, Any] | None = None
) -> StepUpDemand | None:
    """What this save asks a second factor for, or None when it asks none.

    Every entrance comes together here: a modal wizard that takes a deployment or a
    component out of the list, a save that lowers the marking, and an API call that writes
    the values of a component standing on production.

    ``current`` is the project as it stands now, for an edit that was built on the version its
    session opened at. The production markings are then read from there: another writer can
    have put the deployment on production since, and the delete or the value write this save
    does lands in production even though ``before`` does not say so. Whether the save ITSELF
    moves the marking stays a question about ``before`` and ``after``.
    """
    marked = current if current is not None else before
    for name in sorted(_names(before.get("deployments")) - _names(after.get("deployments"))):
        if requires_production_step_up(StepUpKind.DEPLOYMENT, marked, name):
            return StepUpDemand(StepUpAction.DEPLOYMENT_DELETE, f"de deployment '{name}' te verwijderen", name)
    for name in sorted(_names(before.get("components")) - _names(after.get("components"))):
        if requires_production_step_up(StepUpKind.COMPONENT, marked, name):
            return StepUpDemand(StepUpAction.COMPONENT_DELETE, f"het component '{name}' te verwijderen", name)
    if requires_production_step_up(
        StepUpKind.ENVIRONMENT, before, change=(environment_markings(before), environment_markings(after))
    ):
        return StepUpDemand(StepUpAction.MARKING_SET, StepUpAction.MARKING_SET.phrase)
    if member_list_changed(before, after):
        return StepUpDemand(StepUpAction.ROLE_CHANGE, StepUpAction.ROLE_CHANGE.phrase)
    if _production_values_changed(before, after, marked):
        return StepUpDemand(StepUpAction.ENV_VARS_MANAGE, StepUpAction.ENV_VARS_MANAGE.phrase)
    return None


def _owned_values(component: Any) -> dict[str, Any]:  # noqa: ANN401  # a project-file value
    """The values a service owns on this component, as they are stored."""
    if not isinstance(component, dict):
        return {}
    return {key: component.get(key) for key in OWNED_PROPERTY_KEYS if key in component}


def _production_values_changed(before: dict[str, Any], after: dict[str, Any], marked: dict[str, Any]) -> bool:
    """Whether this save writes the values of a component that stands on production.

    The values can hold secrets, so writing them asks for a second factor wherever they are
    written: on the component itself, and on a component inside a deployment. The portal's
    env-vars window asks for one on its route; this is the same demand on every entrance.

    The values are compared against ``before``, the markings read from ``marked``.
    """
    old = {name: _owned_values(block) for name, block in entries_by_name(before.get("components")).items()}
    new = {name: _owned_values(block) for name, block in entries_by_name(after.get("components")).items()}
    for name in sorted(old.keys() & new.keys()):
        if old[name] != new[name] and requires_production_step_up(StepUpKind.COMPONENT, marked, name):
            return True

    stored = entries_by_name(before.get("deployments"))
    markings = entries_by_name(marked.get("deployments"))
    for name, deployment in entries_by_name(after.get("deployments")).items():
        if name not in stored or effective_environment(markings.get(name, stored[name])) is not Omgeving.PRODUCTIE:
            continue
        if _deployment_values(stored[name]) != _deployment_values(deployment):
            return True
    return False


def _deployment_values(deployment: dict[str, Any]) -> dict[str, Any]:
    """The owned values of every component inside this deployment, by reference."""
    return {
        str(entry.get("reference")): _owned_values(entry)
        for entry in deployment.get("components") or []
        if isinstance(entry, dict)
    }
