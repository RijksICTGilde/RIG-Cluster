"""Editable definitions for the namespace-postgresql-database service (project-level instances,
storage and registry)."""

from __future__ import annotations

from opi.forms.editables.editable import SERVICE_VIRTUALIZE, Editable
from opi.forms.editables.validators import ConfigSettingValidator
from opi.services.catalog.base import ConfigLayer, config_path
from opi.services.catalog.shared.postgres_settings import POSTGRES_INSTANCES, POSTGRES_STORAGE
from opi.services.services_enums import ServiceType

# The bound is the declaration's, like storage below: a form that accepts 5 while the save
# refuses anything above 1 is two rules.
POSTGRESQL_INSTANCES_EDITABLE = Editable(
    yaml_path=POSTGRES_INSTANCES.yaml_path(ServiceType.NAMESPACE_POSTGRESQL_DATABASE, ConfigLayer.PROJECT),
    validator=ConfigSettingValidator(POSTGRES_INSTANCES),
    virtualize=SERVICE_VIRTUALIZE,
)

POSTGRESQL_STORAGE_EDITABLE = Editable(
    yaml_path=POSTGRES_STORAGE.yaml_path(ServiceType.NAMESPACE_POSTGRESQL_DATABASE, ConfigLayer.PROJECT),
    # An option list is not a check: the bound lives in the declaration, which also judges a
    # hand-posted value.
    validator=ConfigSettingValidator(POSTGRES_STORAGE),
    values_provider="PostgresStorageSizeOptionsProvider",
    virtualize=SERVICE_VIRTUALIZE,
)

# The same declaration as COMPONENT_REGISTRY_EDITABLE (image_registries/editables.py): a name
# that no longer exists fails on save, and without registries the field disappears. Empty means
# no registry of our own, so the shared proxy of the cluster.
POSTGRESQL_REGISTRY_EDITABLE = Editable(
    yaml_path=config_path(ConfigLayer.PROJECT, ServiceType.NAMESPACE_POSTGRESQL_DATABASE, "config", "registry"),
    values_provider="ImageRegistryOptionsProvider",
    values_must_exist=True,
    hidden_without_options=True,
    virtualize=SERVICE_VIRTUALIZE,
    remove_when_none=True,
)
