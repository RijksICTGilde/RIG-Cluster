"""The component step of the services modal: tick a newly added service per component.

Round trips through the whole modal path (init, both step submits, final merge,
``apply_modal_edit``), the same way ``test_component_services_edit.py`` does for the
component modal.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from opi.forms.editables.processor import EditableFormProcessor
from opi.forms.visualizers.flows import flow_context_from_base, get_flow
from opi.forms.wizard.mutation import apply_component_services_mutation, apply_services_mutation
from opi.forms.wizard.resolver import resolve_active_section_ids, resolve_active_sections
from opi.forms.wizard.save import apply_modal_edit
from opi.forms.wizard.state import WizardState
from opi.services.services import service_entry_name
from opi.web.router_detail_edit import (
    _fully_owned_list_keys,
    _owned_item_selection_paths,
    _pad_sparse_submission,
    _render_section_html,
)
from opi.web.router_wizard import _extract_section_data, _split_data_across_sections

FLOW_ID = "modal-edit-services"
SERVICES_STEP = "services-edit"
COMPONENT_STEP = "component-services"
PROJECT_SERVICES = ["publish-on-web", "health-check", "keycloak"]


def _project() -> dict[str, Any]:
    """Two components, one of them with config-carrying service records."""
    return {
        "schema-version": "2.7",
        "name": "twee-comp",
        "display-name": "Twee componenten",
        "clusters": ["sandboxed-local"],
        "repositories": [{"name": "main-repo", "url": "https://x", "branch": "main", "path": "."}],
        "services": list(PROJECT_SERVICES),
        "components": [
            {
                "name": "frontend",
                "path": [{"match": "/"}],
                "ports": {"inbound": [8080]},
                "image": "ghcr.io/minbzk/base-images/hello-world:latest",
                "services": [
                    {"reference": "publish-on-web", "config": {"tls": "standard"}},
                    {"reference": "health-check", "config": {"port": 8080, "liveness-path": "/"}},
                    "keycloak",
                ],
            },
            {
                "name": "worker",
                "ports": {"inbound": [9000]},
                "image": "ghcr.io/minbzk/base-images/hello-world:latest",
                "services": ["health-check"],
            },
        ],
        "deployments": [
            {
                "name": "productie",
                "cluster": "sandboxed-local",
                "namespace": "twee-comp",
                "components": [{"reference": "frontend"}, {"reference": "worker"}],
            }
        ],
        "users": [{"email": "admin@sandbox.rijksapp.dev", "roles": ["admin", "ops"]}],
    }


def _init(project: dict[str, Any]) -> tuple[Any, WizardState, EditableFormProcessor]:
    """``modal_wizard_init``: flow from the project, step data split, base data slimmed."""
    flow = get_flow(FLOW_ID, **dict(flow_context_from_base(FLOW_ID, project)))
    processor = EditableFormProcessor()
    for section in flow.sections:
        processor.populate_deferred_fields(project, section.editables)
    step_data = _split_data_across_sections(flow, project)
    state = WizardState(
        flow_id=FLOW_ID,
        current_step=SERVICES_STEP,
        active_sections=resolve_active_section_ids(flow, step_data),
        step_data=step_data,
    )
    state.populate_virt_mappings(flow.sections)
    owned = _fully_owned_list_keys(flow)
    state.base_data = {k: v for k, v in project.items() if k not in owned}
    for list_key, idx in _owned_item_selection_paths(flow):
        items = list(state.base_data[list_key])
        slimmed = dict(items[idx])
        slimmed.pop("services", None)
        items[idx] = slimmed
        state.base_data[list_key] = items
    return flow, state, processor


async def _submit(
    flow: Any, state: WizardState, processor: EditableFormProcessor, section_id: str, body: dict[str, Any]
) -> None:
    """``modal_wizard_submit_step`` for one step."""
    section = next(s for s in flow.sections if s.section_id == section_id)
    yaml_data = state.get_merged_data()
    submitted_yaml, errors = await processor.process_json_submission(
        _pad_sparse_submission(body, flow, section_id),
        section.editables,
        yaml_data,
        edit_mode=True,
        enforcer_context={"project_name": "twee-comp"},
    )
    assert errors == {}
    processor.clear_hidden_depends_on(section.editables, submitted_yaml)
    apply_services_mutation(section.editables, yaml_data, submitted_yaml)
    apply_component_services_mutation(section.editables, yaml_data, submitted_yaml)
    state.step_data[section_id] = _extract_section_data(section.editables, submitted_yaml)


#: What the browser posts back for the frontend's prefilled service fields.
FRONTEND_CONFIG = [
    {"publish-on-web": {"config": {"tls": "standard"}}},
    {"health-check": {"config": {"scheme": "", "port": "8080", "liveness-path": "/"}}},
]


async def _round_trip(project_services: list[str], components: list[dict[str, Any]]) -> dict[str, Any]:
    """Add services in step one, tick them (and fill in their fields) per component in step two, save."""
    project = _project()
    flow, state, processor = _init(copy.deepcopy(project))
    await _submit(flow, state, processor, SERVICES_STEP, {"services": project_services})
    await _submit(flow, state, processor, COMPONENT_STEP, {"components": components})
    return await apply_modal_edit(
        copy.deepcopy(project),
        state.get_merged_data(strip_cleared=False),
        flow=flow,
        active_sections=resolve_active_sections(flow, state.step_data),
        state=state,
        project_name="twee-comp",
    )


def _names(component: dict[str, Any]) -> list[str | None]:
    return [service_entry_name(entry) for entry in component["services"]]


def test_component_step_follows_the_services_step() -> None:
    """The step sits right after the service choice, with a name and a picker per component."""
    flow = get_flow(FLOW_ID, component_count=2)
    assert [s.section_id for s in flow.sections][:2] == [SERVICES_STEP, COMPONENT_STEP]
    paths = [vis.editable.yaml_path for vis in flow.sections[1].editables]
    assert paths[:2] == ["components[0]/name", "components[0]/services"]
    assert "components[1]/services" in paths


def test_component_step_carries_the_service_hooks() -> None:
    """The fields a ticked service hooks into the component form, minus system services."""
    paths = [vis.editable.yaml_path for vis in get_flow(FLOW_ID, component_count=1).sections[1].editables]
    assert "components[0]/services{persistent-storage}/config" in paths
    assert "components[0]/services{health-check}/config/port" in paths
    assert "components[0]/aliases" not in paths
    assert not [path for path in paths if "image-registries" in path]


def test_no_component_step_without_components() -> None:
    assert COMPONENT_STEP not in [s.section_id for s in get_flow(FLOW_ID).sections]
    assert COMPONENT_STEP not in [s.section_id for s in get_flow(FLOW_ID, component_count=0).sections]


def test_flow_context_counts_the_components() -> None:
    assert flow_context_from_base(FLOW_ID, _project()) == {"component_count": 2}


@pytest.mark.parametrize(
    ("services", "visible"),
    [(["publish-on-web"], True), (["sleep-mode", "invite"], False), ([], False)],
)
def test_step_only_shows_for_services_ticked_per_component(services: list[str], visible: bool) -> None:
    flow = get_flow(FLOW_ID, component_count=1)
    active = resolve_active_section_ids(flow, {SERVICES_STEP: {"services": services}})
    assert (COMPONENT_STEP in active) is visible


def test_new_service_starts_unticked() -> None:
    """A service added in step one is offered on every component, ticked on none."""
    flow, state, _ = _init(_project())
    state.step_data[SERVICES_STEP] = {"services": [*PROJECT_SERVICES, "temp-storage"]}
    section = next(s for s in flow.sections if s.section_id == COMPONENT_STEP)
    html = _render_section_html(section, state.get_merged_data())
    tags = html.split("<")
    new = [tag for tag in tags if 'value="temp-storage"' in tag]
    existing = [tag for tag in tags if 'value="health-check"' in tag]
    assert len(new) == 2
    assert all(" checked" not in tag for tag in new)
    assert all(" checked" in tag for tag in existing)


@pytest.mark.asyncio
async def test_ticked_new_service_lands_on_that_component_only() -> None:
    result = await _round_trip(
        [*PROJECT_SERVICES, "temp-storage"],
        [
            {"services": ["publish-on-web", "health-check", "keycloak"], "_services-config": FRONTEND_CONFIG},
            {"services": ["health-check", "temp-storage"]},
        ],
    )
    frontend, worker = result["components"]
    assert "temp-storage" not in _names(frontend)
    assert _names(worker) == ["health-check", "temp-storage"]


@pytest.mark.asyncio
async def test_service_config_on_a_component_survives() -> None:
    """Ticking another service leaves the config on the component's other service records."""
    result = await _round_trip(
        [*PROJECT_SERVICES, "temp-storage"],
        [
            {
                "services": ["publish-on-web", "health-check", "keycloak", "temp-storage"],
                "_services-config": FRONTEND_CONFIG,
            },
            {"services": ["health-check"]},
        ],
    )
    by_name = {service_entry_name(e): e for e in result["components"][0]["services"]}
    assert by_name["publish-on-web"] == {"reference": "publish-on-web", "config": {"tls": "standard"}}
    assert by_name["health-check"] == {"reference": "health-check", "config": {"port": 8080, "liveness-path": "/"}}
    assert "temp-storage" in by_name


@pytest.mark.asyncio
async def test_unticked_service_leaves_the_component() -> None:
    result = await _round_trip(
        PROJECT_SERVICES,
        [
            {"services": ["publish-on-web", "health-check"], "_services-config": FRONTEND_CONFIG},
            {"services": ["health-check"]},
        ],
    )
    assert "keycloak" not in _names(result["components"][0])


@pytest.mark.asyncio
async def test_new_volume_is_configured_in_the_same_step() -> None:
    """Adding persistent-storage, ticking it on one component and filling in the volume saves it there."""
    volume = {"name": "uploads", "size": "1Gi", "mount-path": "/uploads"}
    result = await _round_trip(
        [*PROJECT_SERVICES, "persistent-storage"],
        [
            {"services": ["publish-on-web", "health-check", "keycloak"], "_services-config": FRONTEND_CONFIG},
            {
                "services": ["health-check", "persistent-storage"],
                "_services-config": [{"persistent-storage": {"config": [volume]}}],
            },
        ],
    )
    frontend, worker = result["components"]
    assert "persistent-storage" not in _names(frontend)
    by_name = {service_entry_name(e): e for e in worker["services"]}
    assert by_name["persistent-storage"] == {"reference": "persistent-storage", "config": [volume]}


@pytest.mark.asyncio
async def test_config_of_a_service_the_step_does_not_show_survives_on_every_component() -> None:
    """A component's image-registries record keeps its registry on every component.

    The step shows no field for it (the service is not ticked per component), so the only
    copy of that config is the one in the project file.
    """
    project = _project()
    project["services"].append(
        {
            "name": "image-registries",
            "config": {"registries": [{"name": "ghcr", "upstream": "ghcr.io", "username": "u", "password": "p"}]},
        }
    )
    registry = {"reference": "image-registries", "config": {"registry": "ghcr"}}
    for component in project["components"]:
        component["services"].append(dict(registry))

    flow, state, processor = _init(copy.deepcopy(project))
    await _submit(flow, state, processor, SERVICES_STEP, {"services": [*PROJECT_SERVICES, "image-registries"]})
    await _submit(
        flow,
        state,
        processor,
        COMPONENT_STEP,
        {
            "components": [
                {"services": ["publish-on-web", "health-check", "keycloak"], "_services-config": FRONTEND_CONFIG},
                {"services": ["health-check"]},
            ]
        },
    )
    result = await apply_modal_edit(
        copy.deepcopy(project),
        state.get_merged_data(strip_cleared=False),
        flow=flow,
        active_sections=resolve_active_sections(flow, state.step_data),
        state=state,
        project_name="twee-comp",
    )
    for component in result["components"]:
        by_name = {service_entry_name(entry): entry for entry in component["services"]}
        assert by_name["image-registries"] == registry
