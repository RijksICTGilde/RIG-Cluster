"""Tests for API validation profiles and validate_api_payload helper."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from opi.api.validation import (
    ADD_COMPONENT_TO_DEPLOYMENT_VALIDATORS,
    ADD_COMPONENT_VALIDATORS,
    UPDATE_IMAGE_VALIDATORS,
    UPSERT_DEPLOYMENT_VALIDATORS,
    validate_api_payload,
)
from opi.forms.editables.converters import ContainerImageConverter
from opi.forms.editables.editable import Editable
from opi.forms.editables.engine import convert_fields
from opi.forms.editables.fields.components import (
    COMPONENT_IMAGE_EDITABLE,
    COMPONENT_NAME_EDITABLE,
    COMPONENT_PATH_MATCH_EDITABLE,
)
from opi.forms.editables.fields.domains import WIZARD_DEPLOYMENT_NAME_EDITABLE
from opi.forms.editables.validators import ContainerImageValidator

# ---------------------------------------------------------------------------
# validate_api_payload
# ---------------------------------------------------------------------------


class TestValidateApiPayload:
    async def test_valid_payload_passes(self):
        validators = {
            "name": Editable(yaml_path="x", required=True),
        }
        result = await validate_api_payload({"name": "myapp"}, validators)
        assert result["name"] == "myapp"

    async def test_invalid_payload_raises_422(self):
        validators = {
            "name": Editable(yaml_path="x", required=True),
        }
        with pytest.raises(HTTPException) as exc_info:
            await validate_api_payload({"name": ""}, validators)
        assert exc_info.value.status_code == 422
        assert "field_errors" in exc_info.value.detail
        assert "name" in exc_info.value.detail["field_errors"]

    async def test_missing_required_raises_422(self):
        validators = {
            "name": Editable(yaml_path="x", required=True),
        }
        with pytest.raises(HTTPException) as exc_info:
            await validate_api_payload({}, validators)
        assert exc_info.value.status_code == 422

    async def test_convert_applies_converters(self):
        validators = {
            "image": Editable(
                yaml_path="x",
                validator=ContainerImageValidator(),
                converter=ContainerImageConverter(),
            ),
        }
        # lowercase image passes validation
        result = await validate_api_payload({"image": "nginx:latest"}, validators, convert=True)
        assert result["image"] == "nginx:latest"

    async def test_convert_with_uppercase_fails_validation(self):
        validators = {
            "image": Editable(
                yaml_path="x",
                validator=ContainerImageValidator(),
                converter=ContainerImageConverter(),
            ),
        }
        with pytest.raises(HTTPException) as exc_info:
            await validate_api_payload({"image": "Nginx:Latest"}, validators, convert=True)
        assert exc_info.value.status_code == 422

    async def test_enforcer_error_in_response(self):
        class FailingEnforcer:
            async def enforce(self, value, context):
                raise ValueError("Business rule violated")

        with pytest.raises(HTTPException) as exc_info:
            await validate_api_payload({}, {}, enforcers=[FailingEnforcer()])
        assert exc_info.value.status_code == 422
        assert "errors" in exc_info.value.detail
        assert "Business rule violated" in exc_info.value.detail["errors"]


# ---------------------------------------------------------------------------
# ADD_COMPONENT_VALIDATORS profile
# ---------------------------------------------------------------------------


class TestAddComponentProfile:
    async def test_valid_component(self):
        payload = {
            "name": "myapp",
            "image": "nginx:latest",
            "path": "/",
            "cpu_limit": "500m",
            "memory_limit": "512Mi",
        }
        result = await validate_api_payload(payload, ADD_COMPONENT_VALIDATORS)
        assert result == payload

    async def test_invalid_component_name(self):
        payload = {"name": "MY-APP", "image": "nginx:latest"}
        with pytest.raises(HTTPException) as exc_info:
            await validate_api_payload(payload, ADD_COMPONENT_VALIDATORS)
        assert exc_info.value.status_code == 422
        assert "name" in exc_info.value.detail["field_errors"]

    async def test_invalid_image(self):
        payload = {"name": "myapp", "image": "Nginx:Latest"}
        with pytest.raises(HTTPException) as exc_info:
            await validate_api_payload(payload, ADD_COMPONENT_VALIDATORS)
        assert exc_info.value.status_code == 422
        assert "image" in exc_info.value.detail["field_errors"]

    async def test_invalid_path(self):
        payload = {"name": "myapp", "image": "nginx:latest", "path": "no-slash"}
        with pytest.raises(HTTPException) as exc_info:
            await validate_api_payload(payload, ADD_COMPONENT_VALIDATORS)
        assert exc_info.value.status_code == 422
        assert "path" in exc_info.value.detail["field_errors"]

    async def test_invalid_cpu_limit(self):
        payload = {"name": "myapp", "image": "nginx:latest", "cpu_limit": "999m"}
        with pytest.raises(HTTPException) as exc_info:
            await validate_api_payload(payload, ADD_COMPONENT_VALIDATORS)
        assert exc_info.value.status_code == 422
        assert "cpu_limit" in exc_info.value.detail["field_errors"]

    async def test_invalid_memory_limit(self):
        payload = {"name": "myapp", "image": "nginx:latest", "memory_limit": "8Gi"}
        with pytest.raises(HTTPException) as exc_info:
            await validate_api_payload(payload, ADD_COMPONENT_VALIDATORS)
        assert exc_info.value.status_code == 422
        assert "memory_limit" in exc_info.value.detail["field_errors"]

    async def test_optional_fields_absent_ok(self):
        payload = {"name": "myapp", "image": "nginx:latest"}
        result = await validate_api_payload(payload, ADD_COMPONENT_VALIDATORS)
        assert result == payload

    async def test_component_name_too_long(self):
        payload = {"name": "a" * 64, "image": "nginx:latest"}
        with pytest.raises(HTTPException) as exc_info:
            await validate_api_payload(payload, ADD_COMPONENT_VALIDATORS)
        assert exc_info.value.status_code == 422

    async def test_component_name_at_max_length_ok(self):
        payload = {"name": "a" * 63, "image": "nginx:latest"}
        result = await validate_api_payload(payload, ADD_COMPONENT_VALIDATORS)
        assert result == payload

    async def test_env_vars_is_validated_without_being_converted(self):
        """The spec encrypts env vars against the project; the field map must not (RC-603)."""
        assert ADD_COMPONENT_VALIDATORS["env_vars"].converter is None
        assert convert_fields({"env_vars": "PORT: 010"}, ADD_COMPONENT_VALIDATORS) == {"env_vars": "PORT: 010"}

    async def test_invalid_env_vars(self):
        payload = {"name": "myapp", "image": "nginx:latest", "env_vars": "PORT 8080"}
        with pytest.raises(HTTPException) as exc_info:
            await validate_api_payload(payload, ADD_COMPONENT_VALIDATORS)
        assert exc_info.value.status_code == 422
        assert "env_vars" in exc_info.value.detail["field_errors"]


# ---------------------------------------------------------------------------
# ADD_COMPONENT_TO_DEPLOYMENT_VALIDATORS profile
# ---------------------------------------------------------------------------


class TestAddComponentToDeploymentProfile:
    async def test_valid(self):
        payload = {"component_name": "myapp", "image": "nginx:latest"}
        result = await validate_api_payload(payload, ADD_COMPONENT_TO_DEPLOYMENT_VALIDATORS)
        assert result == payload

    async def test_invalid_component_name(self):
        payload = {"component_name": "MY-APP", "image": "nginx:latest"}
        with pytest.raises(HTTPException) as exc_info:
            await validate_api_payload(payload, ADD_COMPONENT_TO_DEPLOYMENT_VALIDATORS)
        assert exc_info.value.status_code == 422

    async def test_missing_required_component_name(self):
        payload = {"image": "nginx:latest"}
        with pytest.raises(HTTPException) as exc_info:
            await validate_api_payload(payload, ADD_COMPONENT_TO_DEPLOYMENT_VALIDATORS)
        assert exc_info.value.status_code == 422
        assert "component_name" in exc_info.value.detail["field_errors"]


# ---------------------------------------------------------------------------
# UPDATE_IMAGE_VALIDATORS profile
# ---------------------------------------------------------------------------


class TestUpdateImageProfile:
    async def test_valid(self):
        payload = {"newImageUrl": "nginx:latest"}
        result = await validate_api_payload(payload, UPDATE_IMAGE_VALIDATORS)
        assert result == payload

    async def test_uppercase_image(self):
        payload = {"newImageUrl": "Nginx:Latest"}
        with pytest.raises(HTTPException) as exc_info:
            await validate_api_payload(payload, UPDATE_IMAGE_VALIDATORS)
        assert exc_info.value.status_code == 422
        assert "newImageUrl" in exc_info.value.detail["field_errors"]

    async def test_missing_required(self):
        with pytest.raises(HTTPException) as exc_info:
            await validate_api_payload({}, UPDATE_IMAGE_VALIDATORS)
        assert exc_info.value.status_code == 422


# ---------------------------------------------------------------------------
# UPSERT_DEPLOYMENT_VALIDATORS profile
# ---------------------------------------------------------------------------


class TestUpsertDeploymentProfile:
    async def test_valid(self):
        payload = {"deploymentName": "production"}
        result = await validate_api_payload(payload, UPSERT_DEPLOYMENT_VALIDATORS)
        assert result == payload

    async def test_invalid_slug(self):
        payload = {"deploymentName": "Production!"}
        with pytest.raises(HTTPException) as exc_info:
            await validate_api_payload(payload, UPSERT_DEPLOYMENT_VALIDATORS)
        assert exc_info.value.status_code == 422

    async def test_missing_required(self):
        with pytest.raises(HTTPException) as exc_info:
            await validate_api_payload({}, UPSERT_DEPLOYMENT_VALIDATORS)
        assert exc_info.value.status_code == 422


# ---------------------------------------------------------------------------
# The API and the form judge a value by the same rule
# ---------------------------------------------------------------------------


class TestProfilesUseTheSharedEditable:
    """No second copy of a rule: each profile entry IS the field's own editable.

    Hand-written copies used to live next to the shared ones. Compared by
    validator identity, because that is what actually decides whether the API
    and the wizard agree on a value.
    """

    def test_deployment_name_uses_the_wizard_rule(self) -> None:
        assert UPSERT_DEPLOYMENT_VALIDATORS["deploymentName"].validator is WIZARD_DEPLOYMENT_NAME_EDITABLE.validator
        assert UPSERT_DEPLOYMENT_VALIDATORS["deploymentName"].yaml_path == WIZARD_DEPLOYMENT_NAME_EDITABLE.yaml_path

    def test_component_name_uses_the_component_rule(self) -> None:
        assert ADD_COMPONENT_TO_DEPLOYMENT_VALIDATORS["component_name"].validator is COMPONENT_NAME_EDITABLE.validator

    def test_image_uses_the_component_rule(self) -> None:
        assert UPDATE_IMAGE_VALIDATORS["newImageUrl"].validator is COMPONENT_IMAGE_EDITABLE.validator

    def test_path_uses_the_component_rule(self) -> None:
        assert ADD_COMPONENT_VALIDATORS["path"].validator is COMPONENT_PATH_MATCH_EDITABLE.validator

    def test_required_is_the_endpoints_own_call(self) -> None:
        """The API may insist on a field the form leaves optional, and vice versa."""
        assert UPDATE_IMAGE_VALIDATORS["newImageUrl"].required is True
        assert COMPONENT_IMAGE_EDITABLE.required is False
        assert ADD_COMPONENT_VALIDATORS["path"].required is False
        assert COMPONENT_PATH_MATCH_EDITABLE.required is True


class TestDeploymentNameFollowsTheWizardRule:
    """A name the wizard refuses must not slip in through the API.

    The API used to hold its own slug rule, which allowed names the wizard
    rejects: longer than a Kubernetes name may be, or ending in a hyphen.
    """

    async def test_trailing_hyphen_is_refused(self) -> None:
        with pytest.raises(HTTPException) as exc_info:
            await validate_api_payload({"deploymentName": "productie-"}, UPSERT_DEPLOYMENT_VALIDATORS)
        assert exc_info.value.status_code == 422

    async def test_too_long_is_refused(self) -> None:
        with pytest.raises(HTTPException) as exc_info:
            await validate_api_payload({"deploymentName": "d" + "e" * 63}, UPSERT_DEPLOYMENT_VALIDATORS)
        assert exc_info.value.status_code == 422

    async def test_a_plain_name_still_passes(self) -> None:
        payload = {"deploymentName": "productie-2"}
        assert await validate_api_payload(payload, UPSERT_DEPLOYMENT_VALIDATORS) == payload
