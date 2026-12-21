"""RC-17 step 1: the postgresql-database `scope` field and the placement helper.

Covers the discriminated-union config model (shared is the default; a dedicated-only
field on a shared database fails loudly) and `opi/services/postgres_scope.py` (which
service means "dedicated", and reading the CNPG config from either source).

RC-550 added: the lock on `scope` itself (`POSTGRES_SCOPE`, `PostgresScopeOptionsProvider`)
and the effective image a dedicated cluster runs (`dedicated_postgres_image`).
"""

from __future__ import annotations

import pytest
from opi.forms.visualizers.bridge import should_render_editable
from opi.forms.visualizers.providers import PostgresScopeOptionsProvider
from opi.services.catalog.config_settings import SettingError, check_setting_changes
from opi.services.catalog.postgresql_database.config_model import PostgresqlDatabaseProjectConfig
from opi.services.catalog.postgresql_database.scope import POSTGRES_SCOPE
from opi.services.catalog.postgresql_database.visualizers import POSTGRES_STORAGE_FIELD
from opi.services.postgres_scope import (
    dedicated_postgres_image,
    get_dedicated_postgres_config,
    postgres_scope,
    project_uses_dedicated_postgres,
)
from opi.services.project_schema import ProjectIntegrityError
from opi.services.project_validation import validate_service_setting_changes
from opi.services.registry import get_service
from opi.services.services_enums import ServiceType
from pydantic import ValidationError
from tests.platform_image_fixtures import TEST_IMAGES

PG = ServiceType.POSTGRESQL_DATABASE.value
NS_PG = ServiceType.NAMESPACE_POSTGRESQL_DATABASE.value


# --- config model ---------------------------------------------------------------


def test_absent_scope_defaults_to_shared():
    cfg = PostgresqlDatabaseProjectConfig.model_validate({})
    assert cfg.root.scope == "shared"


def test_explicit_shared():
    cfg = PostgresqlDatabaseProjectConfig.model_validate({"scope": "shared"})
    assert cfg.root.scope == "shared"


def test_project_scope_carries_cnpg_defaults():
    cfg = PostgresqlDatabaseProjectConfig.model_validate({"scope": "project"})
    dumped = cfg.root.model_dump()
    assert dumped["scope"] == "project"
    assert dumped["instances"] == 1
    assert dumped["storage"] == "1Gi"
    assert dumped["image"].startswith("ghcr.io/cloudnative-pg/postgresql")


def test_project_scope_overrides_cnpg_field():
    cfg = PostgresqlDatabaseProjectConfig.model_validate({"scope": "project", "storage": "20Gi", "instances": 3})
    assert cfg.root.storage == "20Gi"
    assert cfg.root.instances == 3


def test_dedicated_only_field_on_shared_fails_loudly():
    # The whole point of the discriminated union: storage belongs to a dedicated
    # cluster, so it must be rejected on a shared database, not silently ignored.
    with pytest.raises(ValidationError) as exc:
        PostgresqlDatabaseProjectConfig.model_validate({"scope": "shared", "storage": "20Gi"})
    assert "storage" in str(exc.value)


def test_dedicated_only_field_without_scope_still_fails():
    # No scope -> defaults to shared -> still rejects the dedicated-only field.
    with pytest.raises(ValidationError):
        PostgresqlDatabaseProjectConfig.model_validate({"instances": 2})


def test_unknown_scope_value_rejected():
    with pytest.raises(ValidationError):
        PostgresqlDatabaseProjectConfig.model_validate({"scope": "deployment"})


def test_provider_validate_config_uses_the_project_model():
    provider = get_service(ServiceType.POSTGRESQL_DATABASE)
    assert provider.validate_config({"scope": "project", "storage": "5Gi"}).root.storage == "5Gi"
    assert provider.validate_config(None).root.scope == "shared"


# --- placement helper -----------------------------------------------------------


def _project(services: list) -> dict:
    return {"name": "proj", "services": services}


def test_scope_none_when_no_postgres():
    assert postgres_scope(_project(["publish-on-web"])) is None
    assert project_uses_dedicated_postgres(_project(["publish-on-web"])) is False


def test_bare_postgresql_database_is_shared():
    assert postgres_scope(_project(["postgresql-database"])) == "shared"
    assert project_uses_dedicated_postgres(_project(["postgresql-database"])) is False


def test_postgresql_database_scope_project_is_dedicated():
    proj = _project([{"name": PG, "config": {"scope": "project", "storage": "5Gi"}}])
    assert postgres_scope(proj) == "project"
    assert project_uses_dedicated_postgres(proj) is True


def test_postgresql_database_scope_shared_is_shared():
    proj = _project([{"name": PG, "config": {"scope": "shared"}}])
    assert postgres_scope(proj) == "shared"
    assert project_uses_dedicated_postgres(proj) is False


def test_namespace_postgresql_database_is_dedicated():
    proj = _project([{"name": NS_PG, "config": {"storage": "5Gi"}}])
    assert postgres_scope(proj) == "project"
    assert project_uses_dedicated_postgres(proj) is True


def test_get_dedicated_config_from_scope_project():
    proj = _project([{"name": PG, "config": {"scope": "project", "storage": "7Gi", "instances": 2}}])
    config = get_dedicated_postgres_config(proj)
    assert config["storage"] == "7Gi"
    assert config["instances"] == 2
    # scope is dropped so the result matches the namespace config field set exactly.
    assert "scope" not in config


def test_get_dedicated_config_from_scope_project_resolves_the_image_from_version():
    """``version`` is dropped and ``image`` becomes the one the chosen version runs."""
    proj = _project([{"name": PG, "config": {"scope": "project", "version": "18"}}])
    config = get_dedicated_postgres_config(proj)
    assert config["image"] == TEST_IMAGES["postgres-18"]
    assert "version" not in config


def test_get_dedicated_config_keeps_an_explicit_image():
    proj = _project([{"name": PG, "config": {"scope": "project", "version": "17", "image": "ghcr.io/x/custom:1"}}])
    config = get_dedicated_postgres_config(proj)
    assert config["image"] == "ghcr.io/x/custom:1"
    assert "version" not in config


def test_get_dedicated_config_from_namespace_service():
    proj = _project([{"name": NS_PG, "config": {"storage": "7Gi", "instances": 2}}])
    config = get_dedicated_postgres_config(proj)
    assert config["storage"] == "7Gi"
    assert config["instances"] == 2


def test_both_dedicated_sources_yield_the_same_field_set():
    # Same field set regardless of which service asked for a dedicated cluster.
    from_scope = get_dedicated_postgres_config(_project([{"name": PG, "config": {"scope": "project"}}]))
    from_namespace = get_dedicated_postgres_config(_project([{"name": NS_PG, "config": {}}]))
    assert set(from_scope) == set(from_namespace)


# --- dedicated_postgres_image (RC-550) --------------------------------------------


def test_dedicated_image_follows_the_version_by_default():
    proj = _project([{"name": PG, "config": {"scope": "project"}}])
    assert dedicated_postgres_image(proj) == TEST_IMAGES["postgres-17"]


def test_dedicated_image_follows_an_explicit_version():
    proj = _project([{"name": PG, "config": {"scope": "project", "version": "18"}}])
    assert dedicated_postgres_image(proj) == TEST_IMAGES["postgres-18"]


def test_an_explicit_image_wins_over_the_version():
    proj = _project([{"name": PG, "config": {"scope": "project", "version": "18", "image": "ghcr.io/x/custom:1"}}])
    assert dedicated_postgres_image(proj) == "ghcr.io/x/custom:1"


def test_the_namespace_service_follows_the_same_rule():
    proj = _project([{"name": NS_PG, "config": {"image": "ghcr.io/x/custom:1"}}])
    assert dedicated_postgres_image(proj) == "ghcr.io/x/custom:1"


# --- the lock on scope itself (RC-550) --------------------------------------------


class TestTheScopeIsFixedOnceSet:
    """``POSTGRES_SCOPE.locked``, judged by ``check_setting_changes`` on every write road,
    exactly like ``TestTheVersionIsFixedOnceSet`` in ``test_postgres_version.py``."""

    def _change(self, previous_entries: list, new_entries: list) -> None:
        validate_service_setting_changes(_project(previous_entries), _project(new_entries))

    def test_shared_to_project_is_refused(self) -> None:
        with pytest.raises(ProjectIntegrityError, match="ligt vast"):
            self._change([PG], [{"name": PG, "config": {"scope": "project"}}])

    def test_project_to_shared_is_refused(self) -> None:
        with pytest.raises(ProjectIntegrityError, match="ligt vast"):
            self._change([{"name": PG, "config": {"scope": "project"}}], [PG])

    def test_the_same_scope_is_no_change(self) -> None:
        self._change(
            [{"name": PG, "config": {"scope": "project"}}],
            [{"name": PG, "config": {"scope": "project"}}],
        )

    def test_a_bare_entry_and_an_explicit_shared_are_the_same(self) -> None:
        """Absent means ``shared`` on both sides, so spelling it out changes nothing."""
        self._change([PG], [{"name": PG, "config": {"scope": "shared"}}])

    def test_a_newly_added_service_may_pick_project(self) -> None:
        """No previous block to judge: adding the database is not a change."""
        self._change([], [{"name": PG, "config": {"scope": "project"}}])

    def test_the_lock_rides_on_the_declaration(self) -> None:
        assert POSTGRES_SCOPE.locked
        assert POSTGRES_SCOPE.judges_changes
        assert POSTGRES_SCOPE.locked in POSTGRES_SCOPE.latitude()
        with pytest.raises(SettingError, match="ligt vast"):
            check_setting_changes([POSTGRES_SCOPE], {"scope": "shared"}, {"scope": "project"}, POSTGRES_SCOPE.layers[0])


# --- the wizard field (RC-550) -----------------------------------------------------


class TestPostgresScopeOptionsProvider:
    def test_a_new_database_may_pick_either(self) -> None:
        options = PostgresScopeOptionsProvider(yaml_data=_project([])).get_options()
        assert [o["value"] for o in options] == ["shared", "project"]
        assert all(o["description"] for o in options)

    def test_a_standing_shared_database_offers_only_shared(self) -> None:
        standing = _project([{"name": PG, "config": {"scope": "shared"}}]) | {"existing_services": [PG]}
        options = PostgresScopeOptionsProvider(current_value="shared", yaml_data=standing).get_options()
        assert [o["value"] for o in options] == ["shared"]

    def test_a_standing_dedicated_database_offers_only_project(self) -> None:
        standing = _project([{"name": PG, "config": {"scope": "project"}}]) | {"existing_services": [PG]}
        options = PostgresScopeOptionsProvider(current_value="project", yaml_data=standing).get_options()
        assert [o["value"] for o in options] == ["project"]


class TestPostgresStorageFieldVisibility:
    """``POSTGRES_STORAGE_FIELD`` sits behind ``scope``: a shared database has no volume of
    its own (RC-550 step 3, ``data-rerender``)."""

    def test_hidden_on_a_shared_database(self) -> None:
        proj = _project([{"name": PG, "config": {"scope": "shared"}}])
        assert should_render_editable(POSTGRES_STORAGE_FIELD, proj) is False

    def test_shown_on_a_dedicated_database(self) -> None:
        proj = _project([{"name": PG, "config": {"scope": "project"}}])
        assert should_render_editable(POSTGRES_STORAGE_FIELD, proj) is True
