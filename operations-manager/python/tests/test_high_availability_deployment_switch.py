"""The high-availability switch on the deployment (RC-629).

A deployment with ten components asked for ten instance counts; one switch now answers for
all of them, and the count per component stays as an override. Measured here: the switch
stands in the deployment-edit form exactly once and outside the component sequence, it only
appears once the project selected the service, and an untouched or unticked switch writes
nothing at all.
"""

from __future__ import annotations

from typing import Any

from opi.forms.editables.processor import EditableFormProcessor
from opi.forms.layout import Sequence
from opi.forms.visualizers.wizard_sections import build_deployment_edit_section
from opi.services.catalog.base import ConfigLayer, config_path
from opi.services.services_enums import ServiceType
from opi.web.router_wizard import _create_renderer

WILDCARD_PATH = config_path(ConfigLayer.DEPLOYMENT, ServiceType.HIGH_AVAILABILITY, "config", "enabled")
PATH = WILDCARD_PATH.replace("[*]", "[0]")


def _project(*, selected: bool = True, enabled: bool | None = None) -> dict[str, Any]:
    deployment: dict[str, Any] = {
        "name": "productie",
        "cluster": "odcn-production",
        "namespace": "demo",
        "components": [{"reference": "web", "image": "ghcr.io/org/web:1"}],
    }
    if enabled is not None:
        deployment["services"] = [{"name": ServiceType.HIGH_AVAILABILITY.value, "config": {"enabled": enabled}}]
    return {
        "name": "demo",
        "services": ["high-availability"] if selected else [],
        "components": [{"name": "web", "type": "single"}],
        "deployments": [deployment],
    }


def _render(project_data: dict[str, Any]) -> str:
    section = build_deployment_edit_section(0)
    return _create_renderer().render_fields_from_editables(
        editables=section.editables, yaml_data=project_data, layout=section.layout or [], edit_mode=True
    )


class TestTheSwitchStandsInTheDeploymentForm:
    def test_exactly_once_and_outside_the_component_sequence(self) -> None:
        section = build_deployment_edit_section(0)
        top_level = [item for item in section.layout or [] if isinstance(item, str)]
        sequences = [item for item in section.layout or [] if isinstance(item, Sequence)]

        assert top_level.count(PATH) == 1
        for sequence in sequences:
            assert PATH not in (sequence.child_layout or [])

    def test_the_form_offers_it_once_the_project_selected_the_service(self) -> None:
        # The posted name, which is the virtualized path: proof the field itself rendered
        # and not just the word in a legend somewhere.
        assert (
            _render(_project()).count('name="deployments[0]/_services-config{high-availability}/config/enabled"') == 1
        )

    def test_without_the_selection_the_switch_is_not_there(self) -> None:
        assert "config/enabled" not in _render(_project(selected=False))

    def test_a_stored_switch_comes_back_ticked(self) -> None:
        assert "checked" in _render(_project(enabled=True))


class TestAnUntouchedSwitchWritesNothing:
    async def test_a_save_that_does_not_mention_it_leaves_the_file_alone(self) -> None:
        project_data = _project()
        section = build_deployment_edit_section(0)
        processor = EditableFormProcessor()

        saved, errors = await processor.process_json_submission({}, section.editables, project_data)

        assert errors == {}
        assert "services" not in saved["deployments"][0]

    async def test_an_unticked_switch_leaves_no_key_and_no_entry(self) -> None:
        section = build_deployment_edit_section(0)
        submitted = {
            "deployments": [{"_services-config": {ServiceType.HIGH_AVAILABILITY.value: {"config": {"enabled": False}}}}]
        }
        processor = EditableFormProcessor()

        saved, errors = await processor.process_json_submission(submitted, section.editables, _project(enabled=True))

        assert errors == {}
        assert not saved["deployments"][0].get("services")


class TestSwitchingOffLeavesNoEntryBehind:
    """A config DELETE on the deployment layer removes the entry, it does not demote it.

    Demoting to a bare name is the right CRUD answer where the entry IS a selection (the
    project, a component). A deployment selects nothing, and ``$defs/deployment-service``
    in the project schema is an object, so a demoted entry is both meaningless and a project
    file the save refuses with a schema error. Measured on the sandbox (RC-629): switching
    the switch off through the API gave a 422 naming ``deployments/0/services/1``.
    """

    def test_the_entry_goes_instead_of_becoming_a_bare_name(self) -> None:
        from opi.services.services import ServiceAdapter

        project_data = _project(enabled=True)
        removed = ServiceAdapter.remove_service_config(
            project_data,
            ServiceType.HIGH_AVAILABILITY.value,
            ConfigLayer.DEPLOYMENT,
            deployment_name="productie",
        )

        assert removed is True
        assert project_data["deployments"][0]["services"] == []
