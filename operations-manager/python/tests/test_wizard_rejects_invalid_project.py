"""The wizard must not hand an invalid project file to the storage layer.

Background: a project whose ``command`` was left empty was written as
``command: []``, which the schema rejects (``minItems: 1``). Nothing in the
wizard checked the finished file, so the rejection first surfaced from the git
step of the background task -- after the wizard session had already been thrown
away, leaving the user on a dead-end page with the raw schema message and no way
back to their input.

These tests pin the three things that fixes it:

- the finished file is schema-checked while the wizard still exists, on BOTH
  paths: the create path checks it before the task is handed the YAML, the edit path
  gets the refusal back from the store inside the same request;
- the create flow keeps its wizard session until the work is accepted;
- a schema violation is placed on the step and field it came from, with a
  step-level fallback when it cannot be placed.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.forms.visualizers.flows import get_flow
from opi.services.project_schema import ProjectSchemaError, validate_project_schema
from opi.web.router_wizard import (
    _locate_schema_error,
    _save_existing_project,
    _schema_path_to_editable_path,
    _start_project_creation,
    _validate_finished_project,
)

AGE_BLOB = "-----BEGIN AGE ENCRYPTED FILE-----\nfake\n-----END AGE ENCRYPTED FILE-----"

OWNER_EMAIL = "owner@example.com"

#: The sections of the flow these saves run: their editables name the writable paths.
EDIT_SECTIONS = list(get_flow("edit-project").sections)


def _valid_project(name: str = "nep-wfo") -> dict[str, Any]:
    """A minimal project file that passes the schema."""
    return {
        "schema-version": 2.6,
        "name": name,
        "display-name": "Nep WFO",
        "clusters": ["odcn-production"],
        "users": [{"email": OWNER_EMAIL, "roles": ["admin", "ops"]}],
        "components": [{"name": "frontend", "image": "nginx:latest"}],
        "config": {
            "age-public-key": "age1publicpublicpublic",
            "age-private-key": AGE_BLOB,
        },
    }


def _project_with_empty_command(name: str = "nep-wfo") -> dict[str, Any]:
    """The real-world offender: a start command left empty writes an empty list."""
    data = _valid_project(name)
    data["components"][0]["command"] = []
    return data


def _request_for(email: str) -> Any:
    """Minimal fake request whose state.user yields the given email."""
    return SimpleNamespace(state=SimpleNamespace(user={"email": email}), app=_task_queue())


def _task_queue() -> Any:
    """A queue that accepts the rollout task a wizard save now starts (RC-483 P1).

    One instance for every fake request, so two requests built the same way still compare
    equal.
    """
    return _TASK_QUEUE


def _build_task_queue() -> Any:
    service = MagicMock()
    service.create_task = AsyncMock(return_value={"task_id": "rollout-1"})
    return SimpleNamespace(state=SimpleNamespace(task_service=service))


_TASK_QUEUE = _build_task_queue()


# ---------------------------------------------------------------------------
# The check itself
# ---------------------------------------------------------------------------


def test_valid_project_passes() -> None:
    _validate_finished_project(_valid_project(), project_name="nep-wfo")


def test_empty_command_is_rejected_with_its_field_path() -> None:
    """The violation that started this: ``command: []`` against ``minItems: 1``."""
    with pytest.raises(ProjectSchemaError) as exc:
        _validate_finished_project(_project_with_empty_command(), project_name="nep-wfo")

    assert exc.value.field_path == "components/0/command"
    assert "components/0/command" in str(exc.value)


def test_rejection_is_logged_as_a_form_bug_with_the_field_path(caplog: pytest.LogCaptureFixture) -> None:
    """It is a bug when the wizard builds this, so it must be findable in the log."""
    with caplog.at_level("WARNING", logger="opi.web.router_wizard"), pytest.raises(ProjectSchemaError):
        _validate_finished_project(_project_with_empty_command(), project_name="nep-wfo")

    assert any("components/0/command" in record.getMessage() for record in caplog.records)


# ---------------------------------------------------------------------------
# Create path: the failure happens in the wizard, not in the git step
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_rejects_invalid_project_before_any_task_is_created() -> None:
    """No async task, so the git step never sees it and never reports it."""
    create_task = AsyncMock(return_value={"task_id": "should-not-happen"})
    clear_state = patch("opi.web.router_wizard.clear_wizard_state").start()

    try:
        with (
            patch("opi.http.task_helpers.create_async_task", create_task),
            pytest.raises(ProjectSchemaError) as exc,
        ):
            await _start_project_creation(_request_for(OWNER_EMAIL), _project_with_empty_command())
    finally:
        patch.stopall()

    assert exc.value.field_path == "components/0/command"
    create_task.assert_not_awaited()
    # The session that holds everything the user typed is still there.
    clear_state.assert_not_called()


@pytest.mark.asyncio
async def test_create_clears_the_session_only_after_the_task_exists() -> None:
    """Order matters: a session cleared first is gone when the submission fails."""
    calls: list[str] = []

    async def _create(**_kwargs: Any) -> dict[str, Any]:
        calls.append("create_async_task")
        return {"task_id": "task-1"}

    with (
        patch("opi.http.task_helpers.create_async_task", _create),
        patch("opi.web.router_wizard.clear_wizard_state", lambda _request: calls.append("clear_wizard_state")),
    ):
        response = await _start_project_creation(_request_for(OWNER_EMAIL), _valid_project())

    assert response.headers["HX-Redirect"] == "/projects/progress/task-1"
    assert calls == ["create_async_task", "clear_wizard_state"]


@pytest.mark.asyncio
async def test_create_keeps_the_session_when_the_task_cannot_be_created() -> None:
    """A failed hand-over must leave the user with their input intact."""
    clear_state = patch("opi.web.router_wizard.clear_wizard_state").start()

    async def _boom(**_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("task service unavailable")

    try:
        with patch("opi.http.task_helpers.create_async_task", _boom), pytest.raises(RuntimeError):
            await _start_project_creation(_request_for(OWNER_EMAIL), _valid_project())
    finally:
        patch.stopall()

    clear_state.assert_not_called()


# ---------------------------------------------------------------------------
# Edit path: same check, same moment (right before storage)
# ---------------------------------------------------------------------------


def _patch_project_manager(stored: dict[str, Any], captured: dict[str, Any]):
    """A store that validates before it writes, as ``ProjectStore.save`` does.

    The edit path has no check of its own: it hands the merged file to the store, and the
    schema violation comes back from there while the wizard is still up. A fake that
    skipped the validation would make this test pass on a file the real store refuses.
    """

    class _FakeProjectManager:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def get_contents(self) -> dict[str, Any]:
            return copy.deepcopy(stored)

        async def save_and_commit_project(self, project_data: dict[str, Any], _message: str, **_kwargs: Any) -> None:
            validate_project_schema(project_data)
            captured["data"] = project_data

        async def close(self) -> None:
            pass

    return patch("opi.manager.project_manager.ProjectManager", _FakeProjectManager)


@pytest.mark.asyncio
async def test_edit_rejects_invalid_project_before_saving() -> None:
    """The edit path hands the MERGED file to the store: the form alone is only a subset."""
    captured: dict[str, Any] = {}
    stored = _valid_project()

    with (
        patch("opi.web.router_wizard.authorize"),
        patch("opi.http.auth.request_authority.authorize"),
        _patch_project_manager(stored, captured),
        patch("opi.web.router_wizard.clear_wizard_state"),
        pytest.raises(ProjectSchemaError) as exc,
    ):
        await _save_existing_project(
            _request_for(OWNER_EMAIL),
            stored["name"],
            {"components": [{"name": "frontend", "image": "nginx:latest", "command": []}]},
            active_sections=EDIT_SECTIONS,
        )

    assert exc.value.field_path == "components/0/command"
    assert "data" not in captured


@pytest.mark.asyncio
async def test_edit_saves_a_valid_project() -> None:
    """The check is a gate, not a wall: a valid edit still goes through."""
    captured: dict[str, Any] = {}
    stored = _valid_project()

    with (
        patch("opi.web.router_wizard.authorize"),
        patch("opi.http.auth.request_authority.authorize"),
        _patch_project_manager(stored, captured),
        patch("opi.web.router_wizard.clear_wizard_state"),
    ):
        await _save_existing_project(
            _request_for(OWNER_EMAIL), stored["name"], {"display-name": "Andere naam"}, active_sections=EDIT_SECTIONS
        )

    assert captured["data"]["display-name"] == "Andere naam"


# ---------------------------------------------------------------------------
# Placing the message: from schema field path to step and field
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("schema_path", "expected"),
    [
        ("components/0/command", "components[0]/command"),
        ("users/2/email", "users[2]/email"),
        ("display-name", "display-name"),
        ("deployments/0/components/1/image", "deployments[0]/components[1]/image"),
    ],
)
def test_schema_path_becomes_an_editable_path(schema_path: str, expected: str) -> None:
    assert _schema_path_to_editable_path(schema_path) == expected


def test_schema_error_is_placed_on_the_step_that_owns_the_field() -> None:
    sections = get_flow("create-project").sections
    located = _locate_schema_error(list(sections), "components/0/command")

    assert located is not None
    section, editable_path = located
    assert section.section_id == "components"
    assert editable_path == "components[0]/command"


def _roos_request() -> SimpleNamespace:
    """Een verzoek dat om de bestaande weergave vraagt.

    _render_step_html leest alleen de weergavekeuze uit het verzoek. Deze tests gaan over
    de roos-uitvoer en over het process_components-filter dat daarbij hoort, dus die
    keuze staat hier expliciet.
    """
    return SimpleNamespace(query_params={"layout": "roos"}, cookies={})


def test_a_placed_message_actually_reaches_the_rendered_step() -> None:
    """Placing it is only half the job: the step must render it at the field.

    The renderer looks errors up by the resolved yaml_path, so the key produced by
    ``_schema_path_to_editable_path`` has to be exactly that. This pins the two ends
    together -- a mismatch would silently show no message at all.
    """
    from opi.forms.visualizers.wizard_sections import COMPONENTS_SECTION
    from opi.web.router_wizard import _render_step_html

    html = _render_step_html(
        _roos_request(),
        COMPONENTS_SECTION,
        yaml_data={"components": [{"name": "web", "image": "nginx:1.25"}]},
        errors={_schema_path_to_editable_path("components/0/command"): ["Het startcommando is ongeldig"]},
    )

    assert "Het startcommando is ongeldig" in html


def test_unplaceable_schema_error_returns_none() -> None:
    """No step owns this, so the caller falls back to a step-level message."""
    sections = get_flow("create-project").sections
    assert _locate_schema_error(list(sections), "config/age-private-key") is None


# ---------------------------------------------------------------------------
# Showing the message must not execute it, and must not repeat the value
# ---------------------------------------------------------------------------


def _project_with_a_payload_in_an_image(payload: str) -> dict[str, Any]:
    """A deployment image the schema pattern rejects, carrying attacker-chosen text.

    This is the real gap: the image field is a plain text field with no validator of
    its own, while the schema puts a ``pattern`` on it -- so the wizard lets the value
    through and the schema is the first thing to say no, with the value quoted in its
    message.
    """
    data = _valid_project()
    data["deployments"] = [
        {
            "name": "dep",
            "cluster": "odcn-production",
            "namespace": "nep-wfo",
            "components": [{"reference": "frontend", "image": payload}],
        }
    ]
    return data


def test_neither_the_reason_nor_the_message_repeats_the_rejected_value() -> None:
    """jsonschema quotes the instance; both are built from the schema only.

    The reason was the value-free half from the start; since RC-463 the message itself is
    built from the field path and that reason, so no caller can leak the value by logging
    or showing ``str(exc)``.
    """
    with pytest.raises(ProjectSchemaError) as exc:
        _validate_finished_project(_project_with_a_payload_in_an_image("geheim abc"), project_name="nep-wfo")

    assert exc.value.field_path == "deployments/0/components/0/image"
    assert exc.value.reason is not None
    assert "geheim abc" not in exc.value.reason
    assert "geheim abc" not in str(exc.value)


def test_the_logged_warning_does_not_leak_the_value(caplog: pytest.LogCaptureFixture) -> None:
    """The edit flow validates the MERGED file, so a rejected value can be a secret."""
    with caplog.at_level("WARNING", logger="opi.web.router_wizard"), pytest.raises(ProjectSchemaError):
        _validate_finished_project(_project_with_a_payload_in_an_image("geheim abc"), project_name="nep-wfo")

    logged = " ".join(record.getMessage() for record in caplog.records)
    assert "deployments/0/components/0/image" in logged
    assert "geheim abc" not in logged


@pytest.mark.parametrize(
    "payload",
    [
        "{{ 7*7 }}",
        # Doubled braces: a defusing that replaces whole delimiter pairs turns "{{{{"
        # back into "{{" ("{ {" + "{ {"), and Jinja then reads "{{ { 7*7: 1 } }}" as a
        # dict literal whose KEY is evaluated. Same trick with more nesting below.
        "{{{{ 7*7: 1 }}}}",
        "{{{{{{{{ 7*7: 1 }}}}}}}}",
        "{% if 7*7 %}{% endif %}",
        "{{{% raw %}{{ 7*7 }}{% endraw %}}}",
    ],
)
def test_a_field_message_cannot_execute_in_the_second_render(payload: str) -> None:
    """Field messages are rendered TWICE, so they must not survive as a template.

    ``wizard_step.html.j2`` pipes the HTML this returns through ``process_components``,
    which compiles it as a Jinja template. Escaping does not help -- ``{{ }}`` needs no
    special characters -- and several validators quote the rejected value in their
    message, so a value typed into the form would otherwise be executed server-side.
    """
    from opi.forms.visualizers.wizard_sections import COMPONENTS_SECTION
    from opi.http.render.templates_lotc import templates_lotc
    from opi.web.router_wizard import _render_step_html

    html = _render_step_html(
        _roos_request(),
        COMPONENTS_SECTION,
        yaml_data={"components": [{"name": "web", "image": "nginx:1.25"}]},
        errors={"components[0]/command": [f"Ongeldige waarde: {payload}"]},
    )
    processed = templates_lotc.env.filters["process_components"](html)

    assert "{{" not in html
    assert "{%" not in html
    assert "49" not in processed


@pytest.mark.asyncio
async def test_a_rejected_save_marks_the_field_and_puts_the_text_where_it_is_safe() -> None:
    """End to end over the handler: what lands in the field, and what lands on top.

    The field gets a constant marker (it is rendered into step_html, which is
    re-rendered as a template downstream); the explanation goes in global_errors,
    which the template renders once with autoescaping. Neither carries the value.
    """
    from unittest.mock import MagicMock

    from opi.forms.editables.processor import EditableFormProcessor
    from opi.http.render.templates_lotc import templates_lotc
    from opi.web.router_wizard import SCHEMA_FIELD_MARKER, _do_submit

    payload = "geheim-{{ 7*7 }}"
    rejection = ProjectSchemaError(
        f"Veld 'deployments/0/components/0/image': '{payload}' does not match '^...'",
        field_path="components/0/image",
        reason="de waarde heeft niet de vorm die het schema voorschrijft",
    )

    state = MagicMock()
    state.flow_id = "edit-project"
    state.project_name = "nep-wfo"
    state.current_step = "components"
    state.step_data = {}
    state.staged_attachments = {}
    state.get_merged_data.return_value = {
        "name": "nep-wfo",
        "display-name": "Nep WFO",
        "components": [{"name": "web", "image": "nginx:1.25"}],
    }

    captured: dict[str, Any] = {}

    def _capture(_request: Any, *, template: str, context: dict[str, Any]) -> Any:
        captured.update(context)
        return SimpleNamespace(template_name=template)

    request = SimpleNamespace(
        state=SimpleNamespace(user={"email": OWNER_EMAIL}, csrf_token="t"),
        query_params={},
        cookies={},
    )

    with (
        patch("opi.web.router_wizard.get_wizard_state", return_value=state),
        patch("opi.web.router_wizard.save_wizard_state"),
        patch.object(
            EditableFormProcessor,
            "process_json_submission",
            new=AsyncMock(return_value=({"name": "nep-wfo", "display-name": "Nep WFO"}, {})),
        ),
        patch.object(EditableFormProcessor, "enforce_sections", new=AsyncMock(return_value=[])),
        patch("opi.forms.editables.lifecycle.run_hooks", new=AsyncMock()),
        patch("opi.web.router_wizard._save_existing_project", side_effect=rejection),
        patch("opi.web.router_wizard.render", side_effect=_capture),
    ):
        await _do_submit(request, "edit-project")

    assert captured["errors"] == {"components[0]/image": [SCHEMA_FIELD_MARKER]}
    global_errors = captured["global_errors"]
    assert len(global_errors) == 1
    assert "components/0/image" in global_errors[0]
    assert "de waarde heeft niet de vorm" in global_errors[0]
    assert payload not in global_errors[0]

    step_html = captured["step_html"]
    assert payload not in step_html
    assert "49" not in templates_lotc.env.filters["process_components"](step_html)
