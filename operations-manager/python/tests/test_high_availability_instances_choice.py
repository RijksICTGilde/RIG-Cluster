"""The instance count is a choice out of the declared range.

Measured here: the field is a select built from ``INSTANCES`` and nothing else, a value
outside the range that reaches the processor anyway is a field error rather than a silent
removal, and the API refuses such a count with the sentence from the declaration.
"""

from __future__ import annotations

import copy
import dataclasses
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from opi.forms.editables.processor import EditableFormProcessor
from opi.forms.visualizers.providers import InstancesOptionsProvider
from opi.forms.visualizers.wizard_sections import build_deployment_edit_section
from opi.services.catalog.config_settings import SettingError
from opi.services.catalog.high_availability.instances import INSTANCES
from opi.services.services_enums import ServiceType
from opi.web.router_wizard import _create_renderer

if TYPE_CHECKING:
    from collections.abc import Iterator

SAMPLE_TASK_ID = "550e8400-e29b-41d4-a716-446655440000"
CONFIG_PATH = (
    f"/api/v2/projects/test-project/services/{ServiceType.HIGH_AVAILABILITY.value}"
    "/config/deployment/productie/component/web"
)
FIELD = "deployments[0]/components[0]/services/high-availability/config/instances"


def _project(stored: Any = None) -> dict[str, Any]:
    component: dict[str, Any] = {"reference": "web", "image": "ghcr.io/org/web:1"}
    if stored is not None:
        component["services"] = {ServiceType.HIGH_AVAILABILITY.value: {"config": {"instances": stored}}}
    return {
        "name": "test-project",
        "services": ["high-availability"],
        "components": [{"name": "web", "type": "single"}],
        "deployments": [
            {
                "name": "productie",
                "cluster": "odcn-production",
                "namespace": "demo",
                "components": [component],
            }
        ],
    }


def _submission(value: Any) -> dict[str, Any]:
    return {
        "deployments": [
            {
                "components": [
                    {
                        "reference": "web",
                        "image": "ghcr.io/org/web:1",
                        "services": {ServiceType.HIGH_AVAILABILITY.value: {"config": {"instances": value}}},
                    }
                ]
            }
        ]
    }


async def _save(value: Any, stored: Any = None) -> tuple[dict[str, Any], dict[str, list[str]]]:
    section = build_deployment_edit_section(0, component_count=1)
    saved, errors = await EditableFormProcessor().process_json_submission(
        _submission(value), section.editables, _project(stored), edit_mode=True
    )
    return saved["deployments"][0]["components"][0], errors


def _stored_instances(component: dict[str, Any]) -> Any:
    services = component.get("services") or {}
    return services.get(ServiceType.HIGH_AVAILABILITY.value, {}).get("config", {}).get("instances")


def _refusal_of_the_declaration(value: Any) -> str:
    """The sentence ``INSTANCES`` itself refuses this value with, so no message is retyped."""
    with pytest.raises(SettingError) as refusal:
        INSTANCES.check(value)
    return str(refusal.value)


class TestTheFieldIsASelectOutOfTheDeclaration:
    def test_the_options_are_the_declared_range_plus_the_empty_choice(self) -> None:
        options = InstancesOptionsProvider().get_options()

        assert [option["value"] for option in options] == [
            "",
            *[str(number) for number in range(INSTANCES.minimum, INSTANCES.maximum + 1)],
        ]
        assert options[0]["label"] == "Volgt de deployment"

    def test_a_wider_declaration_lengthens_the_list_by_itself(self) -> None:
        """The numbers live in ``INSTANCES``: raising the maximum needs no second edit."""
        wider = dataclasses.replace(INSTANCES, maximum=INSTANCES.maximum + 3)

        with patch.object(InstancesOptionsProvider, "setting", wider):
            values = [option["value"] for option in InstancesOptionsProvider().get_options()]

        assert values == ["", *[str(number) for number in range(wider.minimum, wider.maximum + 1)]]

    def test_the_form_renders_it_as_a_select_with_those_options(self) -> None:
        section = build_deployment_edit_section(0, component_count=1)

        html = _create_renderer().render_fields_from_editables(
            editables=section.editables, yaml_data=_project(), layout=section.layout or [], edit_mode=True
        )

        assert f'<select id="{FIELD}"' in html
        for number in range(INSTANCES.minimum, INSTANCES.maximum + 1):
            assert f'<option value="{number}">{number}</option>' in html
        assert f'<option value="{INSTANCES.maximum + 1}"' not in html


class TestAValidChoiceIsWritten:
    async def test_a_number_out_of_the_list_lands_as_an_integer(self) -> None:
        component, errors = await _save(str(INSTANCES.maximum))

        assert errors.get(FIELD, []) == []
        assert _stored_instances(component) == INSTANCES.maximum

    async def test_the_empty_choice_leaves_no_key(self) -> None:
        component, errors = await _save("", stored=INSTANCES.maximum)

        assert errors.get(FIELD, []) == []
        assert "services" not in component


class TestAnInvalidValueIsAFieldError:
    """A crafted POST, since the select cannot produce one of these."""

    @pytest.mark.parametrize("value", ["abc", "3", "0"])
    async def test_it_reports_the_sentence_from_the_declaration(self, value: str) -> None:
        component, errors = await _save(value, stored=INSTANCES.maximum)

        assert errors.get(FIELD) == [_refusal_of_the_declaration(value)]
        # Never silently dropped: the key stays, so the field error is what the user reads
        # instead of a count that quietly disappeared.
        assert _stored_instances(component) is not None

    async def test_a_value_the_declaration_accepts_is_never_dropped(self) -> None:
        """The declaration accepts ``+2`` where ``str.isdigit`` does not, and a converter
        that answers None there lets ``remove_when_none`` wipe the key with no field
        error."""
        component, errors = await _save(f"+{INSTANCES.maximum}", stored=INSTANCES.minimum)

        assert errors.get(FIELD, []) == []
        assert _stored_instances(component) == INSTANCES.maximum


@pytest.fixture
def task_service() -> AsyncMock:
    service = AsyncMock()
    service.create_task.return_value = {
        "task_id": SAMPLE_TASK_ID,
        "task_type": "configure_service",
        "status": "pending",
    }
    service.get_task.return_value = None
    return service


@pytest.fixture
def written() -> Iterator[list[dict[str, Any]]]:
    """The write boundary, with the validation the store itself runs on a save.

    ``ProjectStore.save`` calls ``validate_project_structure`` before anything is written,
    so a harness that only records the dict would report an accepted value where the real
    save refuses it. Committed dicts land in the list, and the list stays empty on a refusal.
    """
    from opi.services.project_validation import validate_project_structure

    committed: list[dict[str, Any]] = []

    async def save(data: dict[str, Any], *_args: Any, **_kwargs: Any) -> None:
        await validate_project_structure(data)
        committed.append(copy.deepcopy(data))

    manager = MagicMock()
    manager.get_contents = AsyncMock(side_effect=lambda **_kw: _project())
    manager.save_and_commit_project = AsyncMock(side_effect=save)
    manager.close = AsyncMock(return_value=None)
    with (
        patch("opi.http.project_edit.ProjectManager", return_value=manager),
        patch("opi.http.project_edit.require_api_action"),
        patch("opi.http.task_helpers.create_async_task", new=AsyncMock(return_value={"task_id": SAMPLE_TASK_ID})),
    ):
        yield committed


@pytest.fixture
def api_key(mock_project_service: Any) -> str:
    """The key the project store of ``conftest`` hands out, rather than a second copy of it."""
    return str(mock_project_service.get("test-project").api_key)


@pytest.fixture
def client(
    mock_settings: Any, mock_project_service: Any, task_service: AsyncMock, api_key: str
) -> Iterator[TestClient]:
    from opi.server import create_app

    store = MagicMock()
    store.get.return_value = MagicMock(name="test-project", data=_project(), api_key=api_key, users=[])
    app = create_app()
    app.state.task_service = task_service
    with patch("opi.api.v2.router.get_project_store", return_value=store):
        yield TestClient(app)


class TestTheApiRefusesACountOutsideTheRange:
    @pytest.mark.parametrize("value", ["abc", 0, 3])
    def test_it_is_a_4xx_and_nothing_is_written(
        self, client: TestClient, written: list[dict[str, Any]], api_key: str, value: Any
    ) -> None:
        response = client.put(CONFIG_PATH, headers={"X-API-Key": api_key}, json={"instances": value})

        assert 400 <= response.status_code < 500, response.text
        assert written == []

    def test_the_refusal_carries_the_message_of_the_declaration(
        self, client: TestClient, written: list[dict[str, Any]], api_key: str
    ) -> None:
        response = client.put(CONFIG_PATH, headers={"X-API-Key": api_key}, json={"instances": 3})

        assert f"tussen {INSTANCES.minimum} en {INSTANCES.maximum}" in response.text
        assert written == []

    def test_a_count_inside_the_range_is_written(
        self, client: TestClient, written: list[dict[str, Any]], api_key: str
    ) -> None:
        response = client.put(CONFIG_PATH, headers={"X-API-Key": api_key}, json={"instances": INSTANCES.maximum})

        assert response.status_code in (200, 202), response.text
        assert _stored_instances(written[0]["deployments"][0]["components"][0]) == INSTANCES.maximum
