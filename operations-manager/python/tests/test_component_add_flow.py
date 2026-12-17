"""Adding a component runs through its own add flow (RC-593).

The button on the project page carries the component count at RENDER time, so its index
goes stale the moment anything is added: in a second tab, by someone else, or by the add
that just ran while the progress dialog was still open. ``modal-add-component-`` therefore
treats the index in the URL as a starting point only; ``modal_wizard_init`` works out the
real one from the project as it stands now, exactly as the add-deployment flow does.

The flow registry itself is measured in ``tests/test_detail_edit.py``; here it is the route
and the save.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from opi.forms.visualizers.flows import get_flow
from opi.forms.wizard.save import apply_list_item_merge
from opi.forms.wizard.session import get_modal_state_by_token
from opi.services.project_service import ProjectService, ProjectUser
from opi.services.project_store import get_project_store
from opi.services.user_service import get_user_service

PROJECT_NAME = "toevoegproef"
OWNER_EMAIL = "owner@example.com"

AGE_BLOB = "-----BEGIN AGE ENCRYPTED FILE-----\nfake\n-----END AGE ENCRYPTED FILE-----"

STORED_DATA: dict[str, Any] = {
    "name": PROJECT_NAME,
    "display-name": "Toevoegproef",
    "clusters": ["sandboxed-local"],
    "users": [{"email": OWNER_EMAIL, "roles": ["admin", "ops"]}],
    "config": {
        "api-key": AGE_BLOB,
        "age-public-key": "age1publicpublicpublic",
        "age-private-key": AGE_BLOB,
    },
    "components": [
        {"name": "web", "type": "single", "ports": {"inbound": [80]}},
        {"name": "api", "type": "single", "ports": {"inbound": [81]}},
    ],
    "deployments": [{"name": "prod", "cluster": "sandboxed-local", "namespace": PROJECT_NAME}],
}


@pytest.fixture
def project_service() -> ProjectService:
    service = ProjectService()
    saved_projects = dict(service._projects)
    saved_admins = set(get_user_service()._platform_admin_emails)
    service._projects.clear()
    get_user_service()._platform_admin_emails.clear()
    service.register(
        project_name=PROJECT_NAME,
        api_key=STORED_DATA["config"]["api-key"],
        filename=f"{PROJECT_NAME}.yaml",
        users=[ProjectUser(email=OWNER_EMAIL, role="owner")],
        data=copy.deepcopy(STORED_DATA),
    )
    yield service
    service._projects.clear()
    service._projects.update(saved_projects)
    get_user_service()._platform_admin_emails.clear()
    get_user_service()._platform_admin_emails.update(saved_admins)


@pytest.fixture(autouse=True)
def reads_from_the_store() -> Any:
    """``modal_wizard_init`` fills its session from one store read (data plus version).

    That read goes to git; here the registered state is the source.
    """
    store = MagicMock()
    store.read_for_edit = AsyncMock(return_value=(copy.deepcopy(STORED_DATA), "a" * 40))
    with patch("opi.web.router_detail_edit.get_project_store", return_value=store):
        yield


def _request() -> SimpleNamespace:
    """The request AFTER the gate: that put the project on the state (``authorized_project``)."""
    return SimpleNamespace(
        state=SimpleNamespace(user={"email": OWNER_EMAIL}, authz_project=get_project_store().get(PROJECT_NAME)),
        query_params={},
    )


async def _open(flow_id: str) -> Any:  # the wizard state
    from opi.web.router_detail_edit import modal_wizard_init

    response = await modal_wizard_init(_request(), PROJECT_NAME, flow_id)
    assert response.status_code == 200
    import re

    match = re.search(r'name="_wizard_token" value="([0-9a-f]{32})"', response.body.decode())
    assert match, "no wizard token in the rendered step"
    state = get_modal_state_by_token(match.group(1))
    assert state is not None
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("flow_id", ["modal-add-component-2", "modal-add-component-0"])
async def test_add_opens_an_empty_slot_behind_the_existing_components(
    project_service: ProjectService, flow_id: str
) -> None:
    """Whatever index the button carried, the new component lands at the end of the list."""
    state = await _open(flow_id)

    assert state.flow_id == "modal-add-component-2"
    assert state.base_data["is_new"] is True
    assert state.base_data["existing_component_names"] == ["web", "api"]

    merged = state.get_merged_data()
    components = merged["components"]
    assert len(components) == 3
    assert not components[2].get("name")
    assert components[1]["name"] == "api"


@pytest.mark.asyncio
async def test_add_component_does_not_get_the_deployment_names(project_service: ProjectService) -> None:
    """Those belong to the deployment add; a component's name is checked against components."""
    state = await _open("modal-add-component-1")

    assert "existing_deployment_names" not in state.base_data


@pytest.mark.asyncio
async def test_add_deployment_still_gets_the_deployment_names(project_service: ProjectService) -> None:
    state = await _open("modal-add-deployment-1")

    assert state.base_data["existing_deployment_names"] == ["prod"]
    assert state.flow_id == "modal-add-deployment-1"


@pytest.mark.asyncio
async def test_editing_a_component_past_the_end_is_404(project_service: ProjectService) -> None:
    """The only way to add is the add flow, so an index with no component behind it is gone."""
    from opi.web.router_detail_edit import modal_wizard_init

    with pytest.raises(HTTPException) as exc:
        await modal_wizard_init(_request(), PROJECT_NAME, "modal-edit-component-2")

    assert exc.value.status_code == 404


def _save(existing: dict[str, Any], merged: dict[str, Any], flow_id: str) -> dict[str, Any]:
    """What ``_modal_do_submit`` does with the merged form data: the flow's target decides."""
    result = copy.deepcopy(existing)
    target = get_flow(flow_id).target
    assert target is not None
    apply_list_item_merge(result, copy.deepcopy(merged), target)
    return result


def test_saving_an_add_appends_and_leaves_the_others_alone() -> None:
    stored = copy.deepcopy(STORED_DATA)
    merged = {"components": [{}, {}, {"name": "extra-a", "type": "single"}]}

    result = _save(stored, merged, "modal-add-component-2")

    assert [c["name"] for c in result["components"]] == ["web", "api", "extra-a"]
    assert result["components"][1] == STORED_DATA["components"][1]


def test_two_adds_opened_on_the_same_length_both_land() -> None:
    """Two tabs that both opened at length 2: the second save must not overwrite the first."""
    stored = copy.deepcopy(STORED_DATA)

    first = _save(stored, {"components": [{}, {}, {"name": "extra-a", "type": "single"}]}, "modal-add-component-2")
    # The second session was opened before the first saved, so its index is 2 as well; the
    # merge appends instead of writing at that index.
    second = _save(first, {"components": [{}, {}, {"name": "extra-b", "type": "single"}]}, "modal-add-component-2")

    assert [c["name"] for c in second["components"]] == ["web", "api", "extra-a", "extra-b"]
