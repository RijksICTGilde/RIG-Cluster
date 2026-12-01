"""An authorization wall without ``restrict-access``: a valid state, with a warning.

The wall authenticates, it does not authorize. Without ``restrict-access`` on keycloak
every account in the project realm therefore gets through, SSO Rijk included. RC-521 made
that state legal again (it dropped ``restrict-access`` from the wall's ``requires``), and
this is the other half: whoever leaves the box unticked is told what it means, at the box,
and is never stopped.

Declared as a ``ConfigAdvice`` on keycloak, the service that owns the field. See
``docs/development/services.md`` for the mechanism and ``tests/test_config_advice.py`` for
the generic evaluator.
"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from opi.forms.editables.processor import EditableFormProcessor
from opi.forms.visualizers.bridge import editable_to_form_field
from opi.manager.project.notices import config_advice_warnings
from opi.services.catalog.keycloak.visualizers import KEYCLOAK_RESTRICT_ACCESS
from opi.services.registry import get_service
from opi.services.services import collect_config_advice
from opi.services.services_enums import ServiceType

ENABLED_PATH = "services/keycloak/config/restrict-access/enabled"


def _project(*, wall: bool, restrict: bool | None) -> dict[str, Any]:
    """A project with keycloak, with the wall and the restriction each switchable.

    The wall is a bare string, the form it has in a real file (``funda-xeq.yaml``): a
    service without config carries no dict, which is exactly what the condition has to
    recognise.
    """
    keycloak_config: dict[str, Any] = {"template": "sso-support"}
    if restrict is not None:
        keycloak_config["restrict-access"] = {"enabled": restrict, "realm-role": "allowed-user"}
    services: list[Any] = [{"name": "keycloak", "config": keycloak_config}]
    if wall:
        services.insert(0, "authorization-wall")
    return {"schema-version": 2, "name": "funda-xeq", "services": services}


class TestTheAdviceFires:
    """One message at the checkbox, in every state that calls for it."""

    def test_a_wall_without_a_restrict_block_is_reported(self) -> None:
        notices = collect_config_advice(_project(wall=True, restrict=None))

        assert [n.field_path for n in notices] == [ENABLED_PATH]
        assert "SSO Rijk" in notices[0].message

    def test_an_explicit_false_is_reported_too(self) -> None:
        """``enabled: false`` is how the API and a hand-written file say it; the form
        removes the key instead. Both are the same stand and get the same message."""
        notices = collect_config_advice(_project(wall=True, restrict=False))

        assert [n.field_path for n in notices] == [ENABLED_PATH]

    def test_a_restricted_wall_says_nothing(self) -> None:
        assert collect_config_advice(_project(wall=True, restrict=True)) == []

    def test_without_a_wall_the_box_may_stay_off(self) -> None:
        assert collect_config_advice(_project(wall=False, restrict=False)) == []

    def test_the_wall_is_also_found_as_a_record_entry(self) -> None:
        """A service bound to a component writes itself at project level as a record."""
        project = _project(wall=True, restrict=False)
        project["services"][0] = {"name": "authorization-wall", "config": {}}

        assert [n.field_path for n in collect_config_advice(project)] == [ENABLED_PATH]

    def test_keycloak_declares_it(self) -> None:
        """The reverse proof: the message comes from the declaration, not from an if."""
        definition = get_service(ServiceType.KEYCLOAK).definition
        advice = next(a for a in definition.config_advice if a.expects == ENABLED_PATH)

        assert advice.when == "services/authorization-wall"
        assert advice.expects_true is True

        with patch.object(definition, "config_advice", []):
            assert collect_config_advice(_project(wall=True, restrict=False)) == []


class TestTheFormWarnsAtTheCheckbox:
    """Exit 1: ``field_warnings`` at the field the user is looking at."""

    async def test_the_processor_warns_at_the_checkbox(self) -> None:
        processor = EditableFormProcessor()

        await processor.process_json_submission({}, [], _project(wall=True, restrict=False))

        assert "SSO Rijk" in processor.field_warnings[ENABLED_PATH][0]

    async def test_unticking_the_box_saves(self) -> None:
        """Never a refusal: the same submission that warns is accepted, and the key the
        form removes on an unticked box really goes."""
        from opi.services.catalog.base import ConfigLayer

        section = get_service(ServiceType.KEYCLOAK).config_form_section(ConfigLayer.PROJECT)
        assert section is not None
        submitted = {
            "services": {"keycloak": {"config": {"template": "sso-support", "restrict-access": {"enabled": False}}}}
        }
        processor = EditableFormProcessor()

        saved, errors = await processor.process_json_submission(
            submitted, section.editables, _project(wall=True, restrict=True)
        )

        assert errors == {}
        assert ENABLED_PATH in processor.field_warnings
        assert "enabled" not in saved["services"][1]["config"]["restrict-access"]

    def test_the_checkbox_is_not_locked_by_the_wall(self) -> None:
        """It was: ``locked_by_service="authorization-wall"`` forced the value to true and
        the field to read-only, so the state this warning is about could not be reached in
        the portal at all, and an existing ``enabled: false`` was flipped back on save."""
        field = editable_to_form_field(KEYCLOAK_RESTRICT_ACCESS, _project(wall=True, restrict=None))

        assert field.readonly is False
        assert field.value is not True

    def test_the_rendered_step_carries_the_message_at_the_field(self) -> None:
        """Through the step render itself, so a GET counts too: a modal opened on an
        existing project runs no processor, and the advice would otherwise appear only
        after a save of that same step."""
        from opi.services.catalog.base import ConfigLayer
        from opi.web.router_wizard import _render_step_html

        section = get_service(ServiceType.KEYCLOAK).config_form_section(ConfigLayer.PROJECT)
        assert section is not None

        html = _render_step_html(MagicMock(), section, yaml_data=_project(wall=True, restrict=False))

        # The form path, not the yaml path: inside the wizard the field is virtualized onto
        # the ``_services-config`` root.
        after_box = html.split(f'name="_services-config/{ENABLED_PATH.removeprefix("services/")}"', 1)[1]

        assert "Zonder toegangsbeperking kan iedereen" in after_box
        assert 'name="' not in after_box.split("Zonder toegangsbeperking", 1)[0], (
            "de waarschuwing hoort bij het vinkje, niet bij een veld verderop"
        )

    def test_the_rendered_modal_section_carries_the_message_at_the_field(self) -> None:
        """The other render path: the Configureren button on the project page opens the
        keycloak step through ``_render_section_html``, and that flow has no review screen,
        so the field is the only place the message can land."""
        from opi.forms.visualizers.flows import get_flow
        from opi.web.router_detail_edit import _render_section_html

        section = get_flow("modal-edit-keycloak-config").sections[0]

        html = _render_section_html(section, _project(wall=True, restrict=False))

        after_box = html.split(f'name="_services-config/{ENABLED_PATH.removeprefix("services/")}"', 1)[1]

        assert "Zonder toegangsbeperking kan iedereen" in after_box
        assert 'name="' not in after_box.split("Zonder toegangsbeperking", 1)[0], (
            "de waarschuwing hoort bij het vinkje, niet bij een veld verderop"
        )

    def test_the_rendered_modal_section_stays_clean_with_the_box_ticked(self) -> None:
        from opi.forms.visualizers.flows import get_flow
        from opi.web.router_detail_edit import _render_section_html

        section = get_flow("modal-edit-keycloak-config").sections[0]

        html = _render_section_html(section, _project(wall=True, restrict=True))

        assert "Zonder toegangsbeperking" not in html


class TestTheApiSaysItOnTheWrite:
    """Exit 2: ``warnings`` on the write action, and the write succeeds."""

    def test_the_message_rides_along_as_a_warning(self) -> None:
        warnings = config_advice_warnings(_project(wall=True, restrict=False))

        assert len(warnings) == 1
        assert warnings[0].startswith(f"{ENABLED_PATH}: ")

    async def test_configure_service_warns_and_succeeds(self) -> None:
        with (
            patch("opi.manager.project_manager.KubectlConnector"),
            patch("opi.services.project_key_secret.ProjectKeySecretHandler"),
            patch("opi.generation.manifests.ManifestGenerator"),
            patch("opi.manager.argo_manager.ArgoManager", return_value=MagicMock()),
            patch("opi.manager.bootstrap_manager.BootstrapManager", return_value=MagicMock()),
            patch("opi.manager.delete_project_manager.DeleteProjectManager", return_value=MagicMock()),
            patch("opi.manager.keycloak_manager.KeycloakManager", return_value=MagicMock()),
            patch("opi.manager.minio_manager.MinioManager", return_value=MagicMock()),
            patch("opi.manager.redis_manager.RedisManager", return_value=MagicMock()),
            patch("opi.manager.pvc_manager.PVCManager", return_value=MagicMock()),
        ):
            from opi.manager.project_manager import ProjectManager

            pm = ProjectManager()

        project_data = _project(wall=True, restrict=True)
        project_data["components"] = []
        project_data["deployments"] = []
        pm.get_contents = AsyncMock(return_value=project_data)
        pm.get_name = AsyncMock(return_value="funda-xeq")
        pm.save_and_commit_project = AsyncMock()

        result = await pm.configure_service(
            ServiceType.KEYCLOAK.value, "project", {"template": "sso-support", "restrict-access": {"enabled": False}}
        )

        assert result["success"] is True
        assert any(ENABLED_PATH in warning for warning in result["warnings"])
