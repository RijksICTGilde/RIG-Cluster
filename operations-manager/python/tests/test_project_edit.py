"""The API's own entrance into the editables engine (RC-530).

Covers ``opi/http/project_edit.py``: :func:`edit_project_file` (the validation refusal, the
translation of ``MemberListRefusedError`` into a 422, the plain path) and
:class:`ApiAuthority` (``step_up_is_fresh``, ``actor``). This is the one piece of B9 that had
no direct test yet; the schema-route test only covers the happy/409/404 paths, with
``require_api_action`` mocked out.
"""

from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from opi.core.authz.actions import Action
from opi.forms.editables.editable import Editable
from opi.forms.editables.engine import EditFlow
from opi.forms.editables.validators import RequiredValidator
from opi.forms.wizard.members import MemberListRefusedError
from opi.http.project_edit import ApiAuthority, ApiEntrance, edit_project_file

NAME_EDITABLE = Editable(yaml_path="description", required=True, validator=RequiredValidator())
NAME_FLOW = EditFlow(editables=[NAME_EDITABLE])


def _request(step_up_fresh: bool = False) -> SimpleNamespace:
    return SimpleNamespace(state=SimpleNamespace(step_up_fresh=step_up_fresh))


def _project() -> dict[str, Any]:
    return {"name": "demo", "description": "oud", "components": [], "deployments": [], "services": [], "users": []}


def _run(entrance: ApiEntrance, values: dict[str, Any], data: dict[str, Any] | None = None):
    data = data if data is not None else _project()
    manager = MagicMock()
    manager.get_contents = AsyncMock(side_effect=lambda **_kw: copy.deepcopy(data))
    save = AsyncMock(return_value=None)
    manager.save_and_commit_project = save
    manager.close = AsyncMock(return_value=None)

    with (
        patch("opi.http.project_edit.ProjectManager", return_value=manager),
        patch("opi.http.project_edit.require_api_action"),
    ):
        result = asyncio.run(edit_project_file(_request(), "demo", entrance, values))
    return result, save


def test_a_valid_body_is_merged_and_saved() -> None:
    entrance = ApiEntrance(fields={"description": NAME_EDITABLE}, flow=NAME_FLOW, commit_message="edit")
    result, save = _run(entrance, {"description": "nieuw"})

    assert result.after["description"] == "nieuw"
    assert save.await_args.args[0]["description"] == "nieuw"


def test_a_missing_required_field_refuses_with_422_and_field_errors() -> None:
    entrance = ApiEntrance(fields={"description": NAME_EDITABLE}, flow=NAME_FLOW, commit_message="edit")

    with pytest.raises(HTTPException) as refusal:
        _run(entrance, {})

    assert refusal.value.status_code == 422
    assert "description" in refusal.value.detail["field_errors"]


def test_a_failing_enforcer_refuses_with_422_and_errors() -> None:
    class _AlwaysFails:
        async def enforce(self, data: dict[str, Any], context: dict[str, Any]) -> None:
            raise ValueError("dat mag niet")

    entrance = ApiEntrance(
        fields={"description": NAME_EDITABLE}, flow=NAME_FLOW, commit_message="edit", enforcers=(_AlwaysFails(),)
    )

    with pytest.raises(HTTPException) as refusal:
        _run(entrance, {"description": "nieuw"})

    assert refusal.value.status_code == 422
    assert refusal.value.detail["errors"] == ["dat mag niet"]


def test_a_member_list_refusal_becomes_a_422_instead_of_bubbling_up() -> None:
    """``apply`` can raise this straight from the merge, deep inside ``update_project``."""

    def _submission(_stored: dict[str, Any], _converted: dict[str, Any]) -> dict[str, Any]:
        raise MemberListRefusedError("deze flow bezit de ledenlijst niet")

    entrance = ApiEntrance(fields={}, flow=NAME_FLOW, commit_message="edit", submission=_submission)

    with pytest.raises(HTTPException) as refusal:
        _run(entrance, {})

    assert refusal.value.status_code == 422
    assert refusal.value.detail["errors"] == ["deze flow bezit de ledenlijst niet"]


def test_the_project_manager_is_closed_even_when_the_write_is_refused() -> None:
    """A refusal raised once the merge has started (here: a member-list refusal) still
    closes the manager; one raised by field validation, before it exists, naturally does
    not need to.
    """

    def _submission(_stored: dict[str, Any], _converted: dict[str, Any]) -> dict[str, Any]:
        raise MemberListRefusedError("deze flow bezit de ledenlijst niet")

    entrance = ApiEntrance(fields={}, flow=NAME_FLOW, commit_message="edit", submission=_submission)
    data = _project()
    manager = MagicMock()
    manager.get_contents = AsyncMock(side_effect=lambda **_kw: copy.deepcopy(data))
    manager.save_and_commit_project = AsyncMock(return_value=None)
    manager.close = AsyncMock(return_value=None)

    with (
        patch("opi.http.project_edit.ProjectManager", return_value=manager),
        patch("opi.http.project_edit.require_api_action"),
        pytest.raises(HTTPException),
    ):
        asyncio.run(edit_project_file(_request(), "demo", entrance, {}))

    manager.close.assert_awaited_once()


# ---------------------------------------------------------------------------
# ApiAuthority
# ---------------------------------------------------------------------------


def test_step_up_is_fresh_reads_the_request_state() -> None:
    authority = ApiAuthority(_request(step_up_fresh=True), "demo")
    assert authority.step_up_is_fresh() is True


def test_step_up_is_fresh_defaults_to_false_without_the_attribute() -> None:
    authority = ApiAuthority(SimpleNamespace(state=SimpleNamespace()), "demo")
    assert authority.step_up_is_fresh() is False


def test_require_calls_require_api_action_with_the_given_scope() -> None:
    request = _request()
    authority = ApiAuthority(request, "demo")

    with patch("opi.http.project_edit.require_api_action") as mocked:
        authority.require(Action.COMPONENT_UPDATE, deployment="prod", component="web")

    mocked.assert_called_once_with(
        request, "demo", Action.COMPONENT_UPDATE, deployment="prod", component="web", project_data=None
    )


# ---------------------------------------------------------------------------
# The invariant under project_data
# ---------------------------------------------------------------------------


def test_project_data_moves_the_marking_but_never_the_roles() -> None:
    """``update_project`` weighs against the state the change produces, so the dialog about
    production is asked about the result and not about what was there. The roles must not
    travel with it: a caller who writes themselves into ``users`` as admin in the same change
    would otherwise grant themselves the right that gates it.
    """
    from opi.core.authz.engine import Principal, PrincipalKind, Role
    from opi.http.auth.endpoint_util import require_api_action
    from opi.services.project_service import ProjectSummary, ProjectUser

    stored = ProjectSummary(
        name="demo",
        filename="demo.yaml",
        users=[ProjectUser(email="dev@example.com", role="developer")],
        data=_project(),
    )
    request = _request(step_up_fresh=True)
    request.state.authz_principal = Principal(
        kind=PrincipalKind.HUMAN,
        name="dev@example.com",
        project="demo",
        roles=frozenset({Role.DEVELOPER}),
    )
    after = _project() | {"users": [{"email": "dev@example.com", "role": "admin"}]}

    store = MagicMock()
    store.get = MagicMock(return_value=stored)
    with (
        patch("opi.http.auth.endpoint_util.get_project_store", return_value=store),
        pytest.raises(HTTPException) as refusal,
    ):
        require_api_action(request, "demo", Action.MEMBER_MANAGE, project_data=after)

    assert refusal.value.status_code == 403
