"""Tests for the unified service-config API surface (RC-12 follow-up).

Two layers are exercised:

* the pure data-manipulation core on ``ServiceAdapter`` (``set_service_config`` /
  ``remove_service_config``) -- no I/O, fast, deterministic; and
* the round-trip guarantee that config written through the core is accepted by the
  same validation chokepoint the save path runs (``validate_service_configs``), and
  that a config the service's model rejects is refused.

The core is where a config block lands in the project YAML at the right target
(project / component / deployment / deployment-component). Everything above it (the
async task, the endpoint) is a thin wrapper over this core, so proving the core here
keeps the endpoint tests small.
"""

from __future__ import annotations

import pytest
from opi.services.catalog.base import ConfigLayer
from opi.services.project_schema import ProjectIntegrityError
from opi.services.project_validation import validate_service_configs
from opi.services.services import (
    ServiceAdapter,
    ServiceValidationError,
    service_entry_config,
    service_entry_name,
)
from opi.services.services_enums import ServiceType

#: A realm-admin password only takes an encrypted form (schema version 2.18); the value
#: itself is never read here.
ENCRYPTED_REALM_PASSWORD = "base64+age:QUdFLVZFUlNMRVVURUxE"


def _project() -> dict:
    """A minimal but real-shaped project with one component and one deployment."""
    return {
        "schema-version": 2,
        "name": "demo",
        "services": ["publish-on-web"],
        "components": [
            {"name": "backend", "type": "single", "services": ["publish-on-web"]},
        ],
        "deployments": [
            {
                "name": "deployment-1",
                "cluster": "local",
                "namespace": "demo",
                "components": [{"reference": "backend", "services": []}],
            }
        ],
    }


class TestSetServiceConfigProjectLayer:
    def test_appends_name_config_record_when_absent(self) -> None:
        data = _project()
        ServiceAdapter.set_service_config(
            data,
            ServiceType.AUTHORIZATION_WALL.value,
            ConfigLayer.PROJECT,
            {"banner": "Toegang beperkt"},
        )
        entry = next(e for e in data["services"] if service_entry_name(e) == "authorization-wall")
        assert entry == {"name": "authorization-wall", "config": {"banner": "Toegang beperkt"}}

    def test_promotes_bare_string_in_place_without_duplicating(self) -> None:
        data = _project()
        data["services"].append("keycloak")  # bare string selection
        ServiceAdapter.set_service_config(
            data,
            ServiceType.KEYCLOAK.value,
            ConfigLayer.PROJECT,
            {"template": "algoritmeregister"},
        )
        keycloak_entries = [e for e in data["services"] if service_entry_name(e) == "keycloak"]
        assert len(keycloak_entries) == 1
        assert service_entry_config(keycloak_entries[0]) == {"template": "algoritmeregister"}

    def test_replaces_existing_config_not_merges(self) -> None:
        data = _project()
        ServiceAdapter.set_service_config(
            data, ServiceType.KEYCLOAK.value, ConfigLayer.PROJECT, {"template": "old", "variables": {"a": 1}}
        )
        ServiceAdapter.set_service_config(data, ServiceType.KEYCLOAK.value, ConfigLayer.PROJECT, {"template": "new"})
        entry = next(e for e in data["services"] if service_entry_name(e) == "keycloak")
        assert service_entry_config(entry) == {"template": "new"}

    def test_preserves_schema_version_sibling(self) -> None:
        data = _project()
        data["services"].append({"name": "keycloak", "config": {"template": "x"}, "schema-version": "1.0"})
        ServiceAdapter.set_service_config(data, ServiceType.KEYCLOAK.value, ConfigLayer.PROJECT, {"template": "y"})
        entry = next(e for e in data["services"] if service_entry_name(e) == "keycloak")
        assert entry.get("schema-version") == "1.0"
        assert service_entry_config(entry) == {"template": "y"}


class TestSetServiceConfigComponentLayer:
    def test_writes_reference_config_on_named_component(self) -> None:
        data = _project()
        ServiceAdapter.set_service_config(
            data,
            ServiceType.HEALTH_CHECK.value,
            ConfigLayer.COMPONENT,
            {"scheme": "http", "port": 8080, "liveness-path": "/healthz"},
            component_name="backend",
        )
        comp = next(c for c in data["components"] if c["name"] == "backend")
        entry = next(e for e in comp["services"] if service_entry_name(e) == "health-check")
        assert entry["reference"] == "health-check"
        assert service_entry_config(entry)["port"] == 8080

    def test_unknown_component_raises(self) -> None:
        data = _project()
        with pytest.raises(ServiceValidationError):
            ServiceAdapter.set_service_config(
                data, ServiceType.HEALTH_CHECK.value, ConfigLayer.COMPONENT, {"port": 1}, component_name="nope"
            )

    def test_missing_component_name_raises(self) -> None:
        data = _project()
        with pytest.raises(ServiceValidationError):
            ServiceAdapter.set_service_config(data, ServiceType.HEALTH_CHECK.value, ConfigLayer.COMPONENT, {"port": 1})


class TestImplicitProjectSelection:
    """Configuring a service on a component/deployment implicitly selects it at the
    project level, so a component config write does not require the caller to have
    added the service to the root services list first (structural check
    project_validation.py:288). No explicit project-level config is assumed."""

    def test_component_config_adds_bare_project_selection(self) -> None:
        data = _project()  # no health-check anywhere
        ServiceAdapter.set_service_config(
            data, ServiceType.HEALTH_CHECK.value, ConfigLayer.COMPONENT, {"port": 8080}, component_name="backend"
        )
        project_names = ServiceAdapter.extract_service_names_from_project_services(data["services"])
        assert "health-check" in project_names
        # added as a bare selection, not a config record at project level
        entry = next(e for e in data["services"] if service_entry_name(e) == "health-check")
        assert entry == "health-check"

    def test_deployment_config_adds_bare_project_selection(self) -> None:
        data = _project()
        ServiceAdapter.set_service_config(
            data, ServiceType.MINIO_STORAGE.value, ConfigLayer.DEPLOYMENT, {}, deployment_name="deployment-1"
        )
        assert "minio-storage" in ServiceAdapter.extract_service_names_from_project_services(data["services"])

    def test_existing_project_entry_is_not_duplicated_or_demoted(self) -> None:
        data = _project()
        data["services"].append({"name": "minio-storage", "config": {"existing": True}})
        ServiceAdapter.set_service_config(
            data, ServiceType.MINIO_STORAGE.value, ConfigLayer.DEPLOYMENT, {}, deployment_name="deployment-1"
        )
        minio_entries = [e for e in data["services"] if service_entry_name(e) == "minio-storage"]
        assert len(minio_entries) == 1
        assert service_entry_config(minio_entries[0]) == {"existing": True}  # project config preserved

    def test_project_config_does_not_add_a_second_entry(self) -> None:
        data = _project()
        ServiceAdapter.set_service_config(data, ServiceType.KEYCLOAK.value, ConfigLayer.PROJECT, {"template": "x"})
        assert len([e for e in data["services"] if service_entry_name(e) == "keycloak"]) == 1


class TestSetServiceConfigDeploymentLayers:
    def test_deployment_layer_writes_on_named_deployment(self) -> None:
        data = _project()
        ServiceAdapter.set_service_config(
            data,
            ServiceType.MINIO_STORAGE.value,
            ConfigLayer.DEPLOYMENT,
            {"foo": "bar"},
            deployment_name="deployment-1",
        )
        dep = next(d for d in data["deployments"] if d["name"] == "deployment-1")
        entry = next(e for e in dep["services"] if service_entry_name(e) == "minio-storage")
        assert entry["reference"] == "minio-storage"

    def test_removing_a_deployment_config_without_platform_fields_drops_the_entry(self) -> None:
        """RC-629: ``_entry_is_its_config`` now says True for every service on the
        deployment layer, not only ``high-availability``: ``$defs/deployment-service`` in
        the project schema requires an object, so demoting to a bare string there would be
        schema-invalid for ANY service, not just the one this task touched."""
        data = _project()
        ServiceAdapter.set_service_config(
            data,
            ServiceType.MINIO_STORAGE.value,
            ConfigLayer.DEPLOYMENT,
            {"foo": "bar"},
            deployment_name="deployment-1",
        )

        changed = ServiceAdapter.remove_service_config(
            data, ServiceType.MINIO_STORAGE.value, ConfigLayer.DEPLOYMENT, deployment_name="deployment-1"
        )

        assert changed is True
        dep = next(d for d in data["deployments"] if d["name"] == "deployment-1")
        assert not dep.get("services")

    def test_deployment_component_layer_writes_a_record_per_volume(self) -> None:
        """``services`` is a MAP on this layer, and the storage pair keeps a record per
        volume under its key, which is where the PVC generation already lives."""
        data = _project()
        ServiceAdapter.set_service_config(
            data,
            ServiceType.PERSISTENT_STORAGE.value,
            ConfigLayer.DEPLOYMENT_COMPONENT,
            [{"reference": "data", "config": {"size": "3Gi"}}],
            deployment_name="deployment-1",
            component_name="backend",
        )
        dep = next(d for d in data["deployments"] if d["name"] == "deployment-1")
        comp = next(c for c in dep["components"] if c["reference"] == "backend")
        assert comp["services"]["persistent-storage"] == [{"reference": "data", "config": {"size": "3Gi"}}]

    def test_a_second_write_keeps_the_platform_state_of_that_volume(self) -> None:
        """The generation lives in the same record, so writing a size may not drop it."""
        data = _project()
        dep = next(d for d in data["deployments"] if d["name"] == "deployment-1")
        comp = next(c for c in dep["components"] if c["reference"] == "backend")
        comp["services"] = {"persistent-storage": [{"reference": "data", "config": {"generation": 2}}]}
        ServiceAdapter.set_service_config(
            data,
            ServiceType.PERSISTENT_STORAGE.value,
            ConfigLayer.DEPLOYMENT_COMPONENT,
            [{"reference": "data", "config": {"size": "3Gi"}}],
            deployment_name="deployment-1",
            component_name="backend",
        )
        assert comp["services"]["persistent-storage"] == [
            {"reference": "data", "config": {"size": "3Gi", "generation": 2}}
        ]

    def test_clearing_one_volume_keeps_its_platform_state(self) -> None:
        """DELETE on this layer means 'drop my override', not 'throw away the generation'."""
        data = _project()
        dep = next(d for d in data["deployments"] if d["name"] == "deployment-1")
        comp = next(c for c in dep["components"] if c["reference"] == "backend")
        comp["services"] = {"persistent-storage": [{"reference": "data", "config": {"size": "3Gi", "generation": 2}}]}

        changed = ServiceAdapter.remove_service_config(
            data,
            ServiceType.PERSISTENT_STORAGE.value,
            ConfigLayer.DEPLOYMENT_COMPONENT,
            deployment_name="deployment-1",
            component_name="backend",
        )

        assert changed is True
        assert comp["services"]["persistent-storage"] == [{"reference": "data", "config": {"generation": 2}}]

    def test_clearing_the_only_volume_without_platform_state_drops_the_service(self) -> None:
        """Nothing left to keep for that volume: the record, and then the service key,
        both go, the same as a cleared config on any other layer."""
        data = _project()
        dep = next(d for d in data["deployments"] if d["name"] == "deployment-1")
        comp = next(c for c in dep["components"] if c["reference"] == "backend")
        comp["services"] = {"persistent-storage": [{"reference": "data", "config": {"size": "3Gi"}}]}

        changed = ServiceAdapter.remove_service_config(
            data,
            ServiceType.PERSISTENT_STORAGE.value,
            ConfigLayer.DEPLOYMENT_COMPONENT,
            deployment_name="deployment-1",
            component_name="backend",
        )

        assert changed is True
        assert "persistent-storage" not in comp["services"]

    def test_clearing_an_absent_service_reports_no_change(self) -> None:
        data = _project()
        changed = ServiceAdapter.remove_service_config(
            data,
            ServiceType.PERSISTENT_STORAGE.value,
            ConfigLayer.DEPLOYMENT_COMPONENT,
            deployment_name="deployment-1",
            component_name="backend",
        )
        assert changed is False


class TestUnknownService:
    def test_unknown_service_name_raises(self) -> None:
        data = _project()
        with pytest.raises(ServiceValidationError):
            ServiceAdapter.set_service_config(data, "not-a-service", ConfigLayer.PROJECT, {})


class TestRoundTripThroughValidationChokepoint:
    """Config written by the core must be accepted by the same chokepoint the save
    path runs (``validate_service_configs``), and a config the model rejects must be
    refused -- with the accepted-field list the endpoint surfaces to the client."""

    def test_valid_project_config_passes_validation(self) -> None:
        data = _project()
        ServiceAdapter.set_service_config(
            data,
            ServiceType.KEYCLOAK.value,
            ConfigLayer.PROJECT,
            {"template": "algoritmeregister", "additional_redirect_uris": ["http://localhost:8080/*"]},
        )
        validate_service_configs(data)  # must not raise

    def test_valid_component_config_passes_validation(self) -> None:
        data = _project()
        ServiceAdapter.set_service_config(
            data,
            ServiceType.HEALTH_CHECK.value,
            ConfigLayer.COMPONENT,
            {"scheme": "http", "port": 8080, "liveness-path": "/healthz"},
            component_name="backend",
        )
        validate_service_configs(data)  # must not raise

    def test_unknown_field_is_rejected(self) -> None:
        data = _project()
        ServiceAdapter.set_service_config(
            data, ServiceType.AUTHORIZATION_WALL.value, ConfigLayer.PROJECT, {"banner": "ok", "bogus": 1}
        )
        with pytest.raises(ProjectIntegrityError):
            validate_service_configs(data)

    def test_cross_domain_access_project_and_deployment_round_trip(self) -> None:
        # The service is API-configurable for free at both layers it declares; a config
        # written by the core is accepted by the same chokepoint the save path runs.
        data = _project()
        ServiceAdapter.set_service_config(
            data,
            ServiceType.CROSS_DOMAIN_ACCESS.value,
            ConfigLayer.PROJECT,
            {
                "outbound": [
                    {
                        "name": "naar-api",
                        "from": {"component": "backend"},
                        "to": {"project": "regelrecht", "deployment": "prod", "component": "api", "port": 8080},
                    }
                ]
            },
        )
        ServiceAdapter.set_service_config(
            data,
            ServiceType.CROSS_DOMAIN_ACCESS.value,
            ConfigLayer.DEPLOYMENT,
            {"outbound": [{"name": "naar-api", "to": {"deployment": "dev"}}]},
            deployment_name="deployment-1",
        )
        validate_service_configs(data)  # must not raise

    def test_a_firewall_rule_that_carries_the_blockade_is_rejected(self) -> None:
        # Switching 949110 off would leave the component on block without blocking anything.
        data = _project()
        ServiceAdapter.set_service_config(
            data,
            ServiceType.WEB_APPLICATION_FIREWALL.value,
            ConfigLayer.COMPONENT,
            {"disabled-rules": [949110]},
            component_name="backend",
        )
        with pytest.raises(ProjectIntegrityError, match="949110"):
            validate_service_configs(data)

    def test_a_firewall_detection_rule_passes_validation(self) -> None:
        data = _project()
        ServiceAdapter.set_service_config(
            data,
            ServiceType.WEB_APPLICATION_FIREWALL.value,
            ConfigLayer.COMPONENT,
            {"disabled-rules": [941100]},
            component_name="backend",
        )
        validate_service_configs(data)  # must not raise

    def test_out_of_range_enum_value_is_rejected(self) -> None:
        data = _project()
        ServiceAdapter.set_service_config(
            data,
            ServiceType.HEALTH_CHECK.value,
            ConfigLayer.COMPONENT,
            {"scheme": "ftp"},  # not in Literal['none','tcp','http','https']
            component_name="backend",
        )
        with pytest.raises(ProjectIntegrityError):
            validate_service_configs(data)


class TestPatchServiceConfigList:
    """The add/remove-by-key patch on list-shaped component configs (RC: vraag 18).

    Storage mounts and attachment couplings change one entry at a time, so a single
    volume or coupling is named instead of the whole list being resent -- the same
    race the ``services`` list had, one level deeper. Remove is by key on the model's
    own ``ITEM_KEY``; add upserts on that key.
    """

    def _backend(self, data: dict) -> dict:
        return next(c for c in data["components"] if c["name"] == "backend")

    def test_add_appends_a_new_entry_and_validates(self) -> None:
        data = _project()
        counts = ServiceAdapter.patch_service_config_list(
            data,
            ServiceType.PERSISTENT_STORAGE.value,
            ConfigLayer.COMPONENT,
            add=[{"name": "data1", "size": "1Gi", "mount-path": "/data1"}],
            remove=[],
            component_name="backend",
        )
        entry = next(e for e in self._backend(data)["services"] if service_entry_name(e) == "persistent-storage")
        assert service_entry_config(entry) == [{"name": "data1", "size": "1Gi", "mount-path": "/data1"}]
        assert counts == {"added": 1, "updated": 0, "removed": 0}
        validate_service_configs(data)  # the merged list passes the save chokepoint

    def test_add_replaces_the_entry_with_the_same_key(self) -> None:
        data = _project()
        self._backend(data)["services"].append(
            {
                "reference": "persistent-storage",
                "config": [
                    {"name": "data1", "size": "1Gi", "mount-path": "/data1"},
                    {"name": "data2", "size": "1Gi", "mount-path": "/data2"},
                ],
            }
        )
        counts = ServiceAdapter.patch_service_config_list(
            data,
            ServiceType.PERSISTENT_STORAGE.value,
            ConfigLayer.COMPONENT,
            add=[{"name": "data2", "size": "500Mi", "mount-path": "/data2"}],
            remove=[],
            component_name="backend",
        )
        entry = next(e for e in self._backend(data)["services"] if service_entry_name(e) == "persistent-storage")
        assert service_entry_config(entry) == [
            {"name": "data1", "size": "1Gi", "mount-path": "/data1"},
            {"name": "data2", "size": "500Mi", "mount-path": "/data2"},
        ]
        assert counts["updated"] == 1
        assert counts["added"] == 0
        validate_service_configs(data)

    def test_remove_drops_only_the_named_entries(self) -> None:
        data = _project()
        self._backend(data)["services"].append(
            {
                "reference": "temp-storage",
                "config": [
                    {"name": "data1", "size": "1Gi", "mount-path": "/data1"},
                    {"name": "data2", "size": "1Gi", "mount-path": "/data2"},
                ],
            }
        )
        counts = ServiceAdapter.patch_service_config_list(
            data,
            ServiceType.TEMP_STORAGE.value,
            ConfigLayer.COMPONENT,
            add=[],
            remove=["data2"],
            component_name="backend",
        )
        entry = next(e for e in self._backend(data)["services"] if service_entry_name(e) == "temp-storage")
        assert service_entry_config(entry) == [{"name": "data1", "size": "1Gi", "mount-path": "/data1"}]
        assert counts == {"added": 0, "updated": 0, "removed": 1}
        validate_service_configs(data)

    def test_remove_an_unknown_key_is_a_no_op(self) -> None:
        data = _project()
        self._backend(data)["services"].append(
            {"reference": "persistent-storage", "config": [{"name": "data1", "size": "1Gi", "mount-path": "/data1"}]}
        )
        counts = ServiceAdapter.patch_service_config_list(
            data,
            ServiceType.PERSISTENT_STORAGE.value,
            ConfigLayer.COMPONENT,
            add=[],
            remove=["no-such-mount"],
            component_name="backend",
        )
        entry = next(e for e in self._backend(data)["services"] if service_entry_name(e) == "persistent-storage")
        assert service_entry_config(entry) == [{"name": "data1", "size": "1Gi", "mount-path": "/data1"}]
        assert counts == {"added": 0, "updated": 0, "removed": 0}

    def test_remove_then_add_replaces_the_entry(self) -> None:
        data = _project()
        self._backend(data)["services"].append(
            {"reference": "persistent-storage", "config": [{"name": "data1", "size": "1Gi", "mount-path": "/data1"}]}
        )
        counts = ServiceAdapter.patch_service_config_list(
            data,
            ServiceType.PERSISTENT_STORAGE.value,
            ConfigLayer.COMPONENT,
            add=[{"name": "data1", "size": "1Gi", "mount-path": "/data1"}],
            remove=["data1"],
            component_name="backend",
        )
        entry = next(e for e in self._backend(data)["services"] if service_entry_name(e) == "persistent-storage")
        assert service_entry_config(entry) == [{"name": "data1", "size": "1Gi", "mount-path": "/data1"}]
        assert counts == {"added": 1, "updated": 0, "removed": 1}

    def test_invalid_entry_is_refused_before_anything_is_written(self) -> None:
        data = _project()
        with pytest.raises(ServiceValidationError):
            ServiceAdapter.patch_service_config_list(
                data,
                ServiceType.PERSISTENT_STORAGE.value,
                ConfigLayer.COMPONENT,
                add=[{"name": "data1", "size": "1Gi"}],  # mount-path missing
                remove=[],
                component_name="backend",
            )
        assert "persistent-storage" not in [service_entry_name(e) for e in self._backend(data)["services"]]
        # a traversal path is refused on the same guard, by the model's own validator
        with pytest.raises(ServiceValidationError):
            ServiceAdapter.patch_service_config_list(
                data,
                ServiceType.PERSISTENT_STORAGE.value,
                ConfigLayer.COMPONENT,
                add=[{"name": "data1", "size": "1Gi", "mount-path": "/../etc"}],
                remove=[],
                component_name="backend",
            )

    def test_attachments_patch_keys_on_the_reference(self) -> None:
        data = _project()
        data["services"].append("attachments")
        counts = ServiceAdapter.patch_service_config_list(
            data,
            ServiceType.ATTACHMENTS.value,
            ConfigLayer.COMPONENT,
            add=[{"reference": "rapport", "provide-as": "env-var", "env-name": "RAPPORT"}],
            remove=[],
            component_name="backend",
        )
        entry = next(e for e in self._backend(data)["services"] if service_entry_name(e) == "attachments")
        assert service_entry_config(entry) == [{"reference": "rapport", "provide-as": "env-var", "env-name": "RAPPORT"}]
        assert counts == {"added": 1, "updated": 0, "removed": 0}

    def test_a_service_without_a_list_model_has_nothing_to_patch(self) -> None:
        data = _project()
        with pytest.raises(ServiceValidationError):
            ServiceAdapter.patch_service_config_list(
                data,
                ServiceType.KEYCLOAK.value,
                ConfigLayer.PROJECT,
                add=[{"template": "x"}],
                remove=[],
            )

    def test_an_unknown_service_is_refused_as_validation(self) -> None:
        data = _project()
        with pytest.raises(ServiceValidationError):
            ServiceAdapter.patch_service_config_list(
                data,
                "not-a-service",
                ConfigLayer.COMPONENT,
                add=[],
                remove=["x"],
                component_name="backend",
            )


#: The two storage services, which share one config model and therefore one code path.
#: Both are asserted rather than one, because "temp-storage does the same thing" was a
#: claim in the report and a claim is not a test.
STORAGE_SERVICES = [ServiceType.PERSISTENT_STORAGE.value, ServiceType.TEMP_STORAGE.value]


class TestListShapedConfigOnBothComponentStates:
    """The write half of the storing, on the layer that actually touches the project file.

    The route only enqueues a task, so from HTTP a component that already has the service
    and one that does not are the same request; the difference lands here. Four cases per
    service, because they share a code path and a single failure in it would show up in
    only one of them: PUT and PATCH, each on a component that already carries the service
    and on one that does not.

    The PUT has to keep its promise: replace the whole block with the list it was sent.
    Not merge it, not append to it -- an entry that was there and is not in the body is
    gone, which is exactly what makes it a PUT and what makes the PATCH worth having
    beside it.
    """

    def _component(self, data: dict, name: str) -> dict:
        return next(c for c in data["components"] if c["name"] == name)

    def _config_of(self, data: dict, component: str, service_name: str) -> object:
        entry = next(e for e in self._component(data, component)["services"] if service_entry_name(e) == service_name)
        return service_entry_config(entry)

    def _with_storage(self, service_name: str) -> dict:
        """A project where component ``api`` already carries this storage service and
        component ``worker`` does not."""
        data = _project()
        data["components"].append({"name": "worker", "type": "single", "services": []})
        data["components"].append(
            {
                "name": "api",
                "type": "single",
                "services": [
                    {
                        "reference": service_name,
                        "config": [
                            {"name": "oud", "size": "1Gi", "mount-path": "/oud"},
                            {"name": "ouder", "size": "500Mi", "mount-path": "/ouder"},
                        ],
                    }
                ],
            }
        )
        data["services"].append(service_name)
        return data

    @pytest.mark.parametrize("service_name", STORAGE_SERVICES)
    def test_put_replaces_the_whole_block_on_a_component_that_has_it(self, service_name: str) -> None:
        data = self._with_storage(service_name)

        ServiceAdapter.set_service_config(
            data,
            service_name,
            ConfigLayer.COMPONENT,
            [{"name": "data", "size": "1Gi", "mount-path": "/data"}],
            component_name="api",
        )

        # both previous mounts are gone: a PUT replaces, it does not merge
        assert self._config_of(data, "api", service_name) == [{"name": "data", "size": "1Gi", "mount-path": "/data"}]
        validate_service_configs(data)  # the result passes the save chokepoint

    @pytest.mark.parametrize("service_name", STORAGE_SERVICES)
    def test_put_creates_the_block_on_a_component_that_has_it_not(self, service_name: str) -> None:
        data = self._with_storage(service_name)

        ServiceAdapter.set_service_config(
            data,
            service_name,
            ConfigLayer.COMPONENT,
            [{"name": "data", "size": "1Gi", "mount-path": "/data"}],
            component_name="worker",
        )

        assert self._config_of(data, "worker", service_name) == [{"name": "data", "size": "1Gi", "mount-path": "/data"}]
        # and the component that already had it is untouched
        assert [entry["name"] for entry in self._config_of(data, "api", service_name)] == ["oud", "ouder"]
        validate_service_configs(data)

    @pytest.mark.parametrize("service_name", STORAGE_SERVICES)
    def test_patch_adds_one_entry_on_a_component_that_has_it(self, service_name: str) -> None:
        data = self._with_storage(service_name)

        counts = ServiceAdapter.patch_service_config_list(
            data,
            service_name,
            ConfigLayer.COMPONENT,
            add=[{"name": "data", "size": "1Gi", "mount-path": "/data"}],
            remove=[],
            component_name="api",
        )

        assert counts == {"added": 1, "updated": 0, "removed": 0}
        # the entries that were there keep their values: that is the whole point of PATCH
        assert [entry["name"] for entry in self._config_of(data, "api", service_name)] == [
            "oud",
            "ouder",
            "data",
        ]
        validate_service_configs(data)

    @pytest.mark.parametrize("service_name", STORAGE_SERVICES)
    def test_patch_creates_the_block_on_a_component_that_has_it_not(self, service_name: str) -> None:
        data = self._with_storage(service_name)

        counts = ServiceAdapter.patch_service_config_list(
            data,
            service_name,
            ConfigLayer.COMPONENT,
            add=[{"name": "data", "size": "1Gi", "mount-path": "/data"}],
            remove=[],
            component_name="worker",
        )

        assert counts == {"added": 1, "updated": 0, "removed": 0}
        assert self._config_of(data, "worker", service_name) == [{"name": "data", "size": "1Gi", "mount-path": "/data"}]
        validate_service_configs(data)


class TestPlatformManagedFieldsSurviveAWrite:
    """A user's write may not destroy what the platform wrote into the same block.

    ``keycloak.realms`` holds the host, the realm and the AGE-encrypted password of the
    realm-admin account, and nothing else holds that password. The generic PUT dumps with
    ``exclude_unset=True`` and ``set_service_config`` replaces the whole block, so a
    ``PUT {"template": "sso-only"}`` used to leave exactly that and take the realm admin
    with it -- after which the project wedges on the duplicate-admin guard and the only
    ways back are the git history or an administrator on the master realm.
    """

    def _keycloak_project(self) -> dict:
        data = _project()
        data["services"].append(
            {
                "name": "keycloak",
                "config": {
                    "template": "algoritmeregister",
                    "realms": [
                        {
                            "host": "https://keycloak.example",
                            "realm": "demo-odcn",
                            "username": "realm-admin",
                            "password": ENCRYPTED_REALM_PASSWORD,
                        }
                    ],
                },
            }
        )
        return data

    def _keycloak_config(self, data: dict) -> dict:
        return service_entry_config(next(e for e in data["services"] if service_entry_name(e) == "keycloak"))

    def test_the_service_declares_which_fields_are_the_platform_s(self) -> None:
        """The rule is generic: every service answers for itself, through the same kind of
        hook as its other declarations. Keycloak is only where it hurt."""
        from opi.services.registry import get_service

        keycloak = get_service(ServiceType.KEYCLOAK)
        assert keycloak.platform_managed_fields(ConfigLayer.PROJECT) == frozenset({"realms"})
        # realm, credentials and OTP all sit inside that one list, so one marking covers them
        from opi.services.catalog.keycloak.config_model import KeycloakRealm

        assert {"host", "realm", "username", "password", "totp_secret"} <= set(KeycloakRealm.model_fields)

    def test_a_service_that_declares_nothing_keeps_working_as_before(self) -> None:
        from opi.services.registry import get_service

        for service_type in (ServiceType.HEALTH_CHECK, ServiceType.SLEEP_MODE, ServiceType.INVITE):
            service = get_service(service_type)
            for layer in ConfigLayer:
                assert service.platform_managed_fields(layer) == frozenset()

    def test_a_write_without_realms_keeps_the_realm_admin(self) -> None:
        """What the generic PUT actually sends for a body of {"template": "sso-only"}."""
        from opi.services.catalog.keycloak.config_model import KeycloakConfig

        data = self._keycloak_project()
        body = KeycloakConfig.model_validate({"template": "sso-only"})
        sent = body.model_dump(by_alias=True, exclude_unset=True)
        assert sent == {"template": "sso-only"}  # the caller never mentions realms

        ServiceAdapter.set_service_config(data, ServiceType.KEYCLOAK.value, ConfigLayer.PROJECT, sent)

        config = self._keycloak_config(data)
        assert config["template"] == "sso-only"  # the setting the caller did send lands
        assert config["realms"] == [
            {
                "host": "https://keycloak.example",
                "realm": "demo-odcn",
                "username": "realm-admin",
                "password": ENCRYPTED_REALM_PASSWORD,
            }
        ]
        validate_service_configs(data)

    def test_the_stored_value_is_passed_through_untouched(self) -> None:
        """Not re-validated and not re-dumped: the block keeps exactly the bytes it had,
        so no default is expanded into it and no key is renamed to its alias."""
        data = self._keycloak_project()
        before = self._keycloak_config(data)["realms"]
        stored_identity = [dict(realm) for realm in before]

        ServiceAdapter.set_service_config(
            data, ServiceType.KEYCLOAK.value, ConfigLayer.PROJECT, {"template": "sso-only"}
        )

        after = self._keycloak_config(data)["realms"]
        assert after == stored_identity
        assert after[0] is before[0]  # the same object, not a rebuilt copy
        assert "totp_secret" not in after[0]  # an absent optional stayed absent

    def test_the_mutator_is_the_net_under_the_route_s_refusal(self) -> None:
        """The API refuses a body carrying the field (see the router tests). Should any
        other write path ever reach here with one, the stored value still wins -- losing
        the realm admin must not depend on which door the write came through."""
        data = self._keycloak_project()
        ServiceAdapter.set_service_config(
            data,
            ServiceType.KEYCLOAK.value,
            ConfigLayer.PROJECT,
            {
                "template": "sso-only",
                "realms": [{"host": "http://elders", "realm": "x", "username": "u", "password": "p"}],
            },
        )
        assert self._keycloak_config(data)["realms"][0]["password"] == ENCRYPTED_REALM_PASSWORD

    def test_clearing_the_config_keeps_the_platform_field_and_drops_the_rest(self) -> None:
        """DELETE means 'reset my settings', not 'throw away the realm-admin password'."""
        data = self._keycloak_project()
        changed = ServiceAdapter.remove_service_config(data, ServiceType.KEYCLOAK.value, ConfigLayer.PROJECT)

        assert changed is True
        config = self._keycloak_config(data)
        assert "template" not in config
        assert config["realms"][0]["password"] == ENCRYPTED_REALM_PASSWORD
        validate_service_configs(data)

    def test_a_service_without_platform_fields_still_clears_completely(self) -> None:
        data = _project()
        ServiceAdapter.set_service_config(
            data, ServiceType.AUTHORIZATION_WALL.value, ConfigLayer.PROJECT, {"banner": "Toegang beperkt"}
        )
        assert ServiceAdapter.remove_service_config(data, ServiceType.AUTHORIZATION_WALL.value, ConfigLayer.PROJECT)
        assert "authorization-wall" in [service_entry_name(e) for e in data["services"]]
        assert (
            service_entry_config(next(e for e in data["services"] if service_entry_name(e) == "authorization-wall"))
            is None
        )

    def test_a_first_write_on_a_project_without_the_service_is_unaffected(self) -> None:
        data = _project()
        ServiceAdapter.set_service_config(
            data, ServiceType.KEYCLOAK.value, ConfigLayer.PROJECT, {"template": "sso-only"}
        )
        assert self._keycloak_config(data) == {"template": "sso-only"}

    def test_a_tls_write_keeps_the_domain_approvals_and_their_history(self) -> None:
        """publish-on-web is the second block of this shape: the approval verdicts sit
        next to the inherited user settings tls/attachment. An approval is an approver's
        decision plus an audit trail, so a caller setting tls may not clear it."""
        domains = {
            "allowed-domains": [
                {
                    "domain": "voorbeeld.nl",
                    "status": "approved",
                    "history": [{"date": "2026-08-01", "status": "approved", "by": "beheerder", "message": "akkoord"}],
                }
            ]
        }
        data = _project()
        data["services"] = [{"name": "publish-on-web", "config": {"tls": "cluster", "domains": domains}}]

        ServiceAdapter.set_service_config(
            data, ServiceType.PUBLISH_ON_WEB.value, ConfigLayer.PROJECT, {"tls": "provided", "attachment": "cert"}
        )

        config = service_entry_config(next(e for e in data["services"] if service_entry_name(e) == "publish-on-web"))
        assert config["tls"] == "provided"
        assert config["domains"] == domains
        validate_service_configs(data)


class TestPatchListInsideAnObjectConfig:
    """The same add/remove patch on a list that sits INSIDE a config object.

    ``invite.active``, ``cross-domain-access.inbound``/``outbound`` and
    ``sleep-mode.match`` are lists too, but their config block is an object, so until now
    only the PUT reached them -- and a PUT rewrites the block, so adding one entry meant
    resending every other one. Whoever did not know that wiped the rest, which is exactly
    what happened in practice. These tests hold the two things that must be true: one
    entry changes, and everything around it (the other entries AND the sibling fields)
    stays byte-for-byte as it was.
    """

    def _project_config(self, data: dict, service: str) -> dict:
        entry = next(e for e in data["services"] if service_entry_name(e) == service)
        return service_entry_config(entry)

    def test_de_ene_uitnodiging_wisselen_laat_het_buurveld_staan(self) -> None:
        """Vraag 3: a PUT rewrites the whole list, so in a PUT-only world changing the
        invite meant resending the sibling fields too -- and whoever did not know that lost
        them. The PATCH is what makes that unnecessary.

        Adding a SECOND invite is what this test used to do, and that is refused since
        zad-cli point 13: the API presents ``active`` as one entry, so the write that would
        make that untrue is the one that stops (see
        ``tests/test_singular_list_blijft_enkelvoudig.py``). Swapping in one call is the way
        that works, and it exercises the same merge."""
        data = _project()
        data["services"].append(
            {
                "name": "invite",
                "config": {
                    "default-language": "en",
                    "active": [{"key": "eerste-geheim", "realm-roles": ["viewer"], "contact-email": "a@b.nl"}],
                },
            }
        )
        counts = ServiceAdapter.patch_service_config_list(
            data,
            ServiceType.INVITE.value,
            ConfigLayer.PROJECT,
            add=[{"key": "tweede-geheim", "realm-roles": ["editor"]}],
            remove=["eerste-geheim"],
            list_field="active",
        )
        config = self._project_config(data, "invite")
        assert config["active"] == [{"key": "tweede-geheim", "realm-roles": ["editor"]}]
        assert config["default-language"] == "en"  # the sibling field is not rewritten
        assert counts == {"added": 1, "updated": 0, "removed": 1}
        validate_service_configs(data)

    def test_removing_one_invite_keeps_the_other(self) -> None:
        data = _project()
        data["services"].append(
            {
                "name": "invite",
                "config": {
                    "default-language": "nl",
                    "active": [{"key": "eerste-geheim"}, {"key": "tweede-geheim"}],
                },
            }
        )
        counts = ServiceAdapter.patch_service_config_list(
            data,
            ServiceType.INVITE.value,
            ConfigLayer.PROJECT,
            add=[],
            remove=["eerste-geheim"],
            list_field="active",
        )
        config = self._project_config(data, "invite")
        assert config["active"] == [{"key": "tweede-geheim"}]
        assert config["default-language"] == "nl"
        assert counts == {"added": 0, "updated": 0, "removed": 1}
        validate_service_configs(data)

    def test_cross_domain_inbound_add_leaves_outbound_untouched(self) -> None:
        data = _project()
        data["services"].append(
            {
                "name": "cross-domain-access",
                "config": {
                    "inbound": [{"name": "van-portaal", "from": {"project": "portaal", "component": "web"}, "to": {}}],
                    "outbound": [{"name": "naar-api", "to": {"project": "andere", "component": "api", "port": 8080}}],
                },
            }
        )
        counts = ServiceAdapter.patch_service_config_list(
            data,
            ServiceType.CROSS_DOMAIN_ACCESS.value,
            ConfigLayer.PROJECT,
            add=[{"name": "van-monitor", "from": {"project": "monitor", "component": "scraper"}}],
            remove=[],
            list_field="inbound",
        )
        config = self._project_config(data, "cross-domain-access")
        assert [rule["name"] for rule in config["inbound"]] == ["van-portaal", "van-monitor"]
        assert config["outbound"] == [
            {"name": "naar-api", "to": {"project": "andere", "component": "api", "port": 8080}}
        ]
        assert counts == {"added": 1, "updated": 0, "removed": 0}
        validate_service_configs(data)

    def test_cross_domain_outbound_remove_keeps_the_other_rules(self) -> None:
        data = _project()
        data["services"].append(
            {
                "name": "cross-domain-access",
                "config": {
                    "inbound": [{"name": "van-portaal", "from": {"project": "portaal", "component": "web"}}],
                    "outbound": [
                        {"name": "naar-api", "to": {"project": "andere", "component": "api", "port": 8080}},
                        {"name": "naar-log", "to": {"project": "logboek", "component": "in", "port": 443}},
                    ],
                },
            }
        )
        counts = ServiceAdapter.patch_service_config_list(
            data,
            ServiceType.CROSS_DOMAIN_ACCESS.value,
            ConfigLayer.PROJECT,
            add=[],
            remove=["naar-api"],
            list_field="outbound",
        )
        config = self._project_config(data, "cross-domain-access")
        assert [rule["name"] for rule in config["outbound"]] == ["naar-log"]
        assert [rule["name"] for rule in config["inbound"]] == ["van-portaal"]
        assert counts == {"added": 0, "updated": 0, "removed": 1}
        validate_service_configs(data)

    def test_sleep_mode_match_is_a_set_of_plain_patterns(self) -> None:
        """A match pattern has no key field, so the pattern IS its identity: add is a
        union, and adding one that is already there is neither an append nor an error."""
        data = _project()
        data["services"].append(
            {"name": "sleep-mode", "config": {"enabled": True, "match": ["acc-*"], "sleep-after-deploy": "12h"}}
        )
        counts = ServiceAdapter.patch_service_config_list(
            data,
            ServiceType.SLEEP_MODE.value,
            ConfigLayer.PROJECT,
            add=["test-*", "acc-*"],
            remove=[],
            list_field="match",
        )
        config = self._project_config(data, "sleep-mode")
        assert config["match"] == ["acc-*", "test-*"]
        assert config["sleep-after-deploy"] == "12h"  # the sibling fields are not rewritten
        assert config["enabled"] is True
        assert counts == {"added": 1, "updated": 1, "removed": 0}
        validate_service_configs(data)

    def test_sleep_mode_match_remove_drops_only_that_pattern(self) -> None:
        data = _project()
        data["services"].append(
            {"name": "sleep-mode", "config": {"enabled": True, "match": ["acc-*", "test-*"], "wake-mode": "manual"}}
        )
        counts = ServiceAdapter.patch_service_config_list(
            data,
            ServiceType.SLEEP_MODE.value,
            ConfigLayer.PROJECT,
            add=[],
            remove=["acc-*"],
            list_field="match",
        )
        config = self._project_config(data, "sleep-mode")
        assert config["match"] == ["test-*"]
        assert config["wake-mode"] == "manual"
        assert counts == {"added": 0, "updated": 0, "removed": 1}
        validate_service_configs(data)

    def test_an_invalid_pattern_is_refused_by_the_owning_model(self) -> None:
        """A plain-value list has no item model to validate against, so the check has to
        come from the model that owns the list -- here sleep-mode's own match validator."""
        data = _project()
        data["services"].append({"name": "sleep-mode", "config": {"enabled": True, "match": ["acc-*"]}})
        with pytest.raises(ServiceValidationError):
            ServiceAdapter.patch_service_config_list(
                data,
                ServiceType.SLEEP_MODE.value,
                ConfigLayer.PROJECT,
                add=["ac*-*"],  # a '*' in the middle is refused
                remove=[],
                list_field="match",
            )
        assert self._project_config(data, "sleep-mode")["match"] == ["acc-*"]

    def test_patching_a_list_the_service_does_not_have_is_refused(self) -> None:
        data = _project()
        with pytest.raises(ServiceValidationError):
            ServiceAdapter.patch_service_config_list(
                data,
                ServiceType.INVITE.value,
                ConfigLayer.PROJECT,
                add=[{"key": "x"}],
                remove=[],
                list_field="niet-bestaand",
            )

    def test_patching_the_block_as_a_whole_is_still_refused(self) -> None:
        """The root-list patch and the named-list patch are not interchangeable: invite's
        config is an object, so there is nothing to patch without naming a list."""
        data = _project()
        with pytest.raises(ServiceValidationError):
            ServiceAdapter.patch_service_config_list(
                data,
                ServiceType.INVITE.value,
                ConfigLayer.PROJECT,
                add=[{"key": "x"}],
                remove=[],
            )


class TestPortRangeExcludesPrivilegedPorts:
    """Probe/scrape ports must be non-privileged (>=1024): images run non-root, so a
    port below 1024 can never be bound or reached. The constraint lives in the config
    model (the API body's validation source), mirrored by the editable."""

    def test_health_check_rejects_privileged_port(self) -> None:
        from opi.services.catalog.health_check.config_model import HealthCheckConfig
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            HealthCheckConfig.model_validate({"port": 1000})
        HealthCheckConfig.model_validate({"port": 8080})  # non-privileged is fine

    def test_metrics_scraper_rejects_privileged_port(self) -> None:
        from opi.services.catalog.metrics_scraper.config_model import MetricsScraperConfig
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            MetricsScraperConfig.model_validate({"port": 1000})
        MetricsScraperConfig.model_validate({"port": 8080})


class TestRemoveServiceConfig:
    def test_demotes_record_to_bare_string_and_reports_true(self) -> None:
        data = _project()
        ServiceAdapter.set_service_config(
            data, ServiceType.AUTHORIZATION_WALL.value, ConfigLayer.PROJECT, {"banner": "x"}
        )
        removed = ServiceAdapter.remove_service_config(data, ServiceType.AUTHORIZATION_WALL.value, ConfigLayer.PROJECT)
        assert removed is True
        entry = next(e for e in data["services"] if service_entry_name(e) == "authorization-wall")
        assert entry == "authorization-wall"  # still selected, config gone

    def test_absent_service_reports_false(self) -> None:
        data = _project()
        removed = ServiceAdapter.remove_service_config(data, ServiceType.KEYCLOAK.value, ConfigLayer.PROJECT)
        assert removed is False


class TestEndpointHelpers:
    """The registry-driven helpers behind the unified endpoint."""

    def test_supported_targets_derives_from_config_api_fields(self) -> None:
        from opi.api.v2.router import _supported_targets
        from opi.services.registry import get_service

        # keycloak declares config at the project layer only.
        keycloak = get_service(ServiceType.KEYCLOAK)
        assert _supported_targets(keycloak) == ["project"]
        # health-check declares config at the component layer only.
        health = get_service(ServiceType.HEALTH_CHECK)
        assert _supported_targets(health) == ["component"]

    def test_collect_service_config_reports_target_and_config(self) -> None:
        from opi.api.v2.router import _collect_service_config

        data = _project()
        ServiceAdapter.set_service_config(data, ServiceType.KEYCLOAK.value, ConfigLayer.PROJECT, {"template": "algor"})
        ServiceAdapter.set_service_config(
            data, ServiceType.HEALTH_CHECK.value, ConfigLayer.COMPONENT, {"port": 8080}, component_name="backend"
        )
        keycloak_cfg = _collect_service_config(data, "keycloak", target_filter=None)
        assert keycloak_cfg == [{"target": "project", "config": {"template": "algor"}}]

        health_cfg = _collect_service_config(data, "health-check", target_filter=None)
        assert health_cfg == [{"target": "component", "component": "backend", "config": {"port": 8080}}]

    def test_collect_service_config_respects_target_filter(self) -> None:
        from opi.api.v2.router import _collect_service_config

        data = _project()
        ServiceAdapter.set_service_config(
            data, ServiceType.HEALTH_CHECK.value, ConfigLayer.COMPONENT, {"port": 8080}, component_name="backend"
        )
        assert _collect_service_config(data, "health-check", target_filter="project") == []
        assert len(_collect_service_config(data, "health-check", target_filter="component")) == 1


#: Measured API-config coverage: every service and the config targets it exposes.
#: A snapshot guard -- if a service's config declarations change, this fails loudly
#: so the API-configurability of the catalog stays a conscious, reviewed fact.
#: ``namespace-redis``/``platform`` carry no config by design; ``postgresql-database``
#: has a config model but declares it on no layer (a known gap, see the review report).
EXPECTED_API_TARGETS: dict[str, list[str]] = {
    # The two property-owning system services expose no config route: their data is a
    # plain component property, not a block in a services list (RC-25).
    "aliases": [],
    "user-env-vars": [],
    "attachments": ["component"],
    "authorization-wall": ["project"],
    "cross-domain-access": ["project", "deployment"],
    # The health judgement takes no user config; it reads the services' own state (RC-28).
    "deployment-health": [],
    # Switching a deployment off is an action, not a config block to set (RC-524).
    "deployment-shutdown": [],
    "health-check": ["component"],
    "invite": ["project"],
    # RC-587: the instance count is per component per deployment. RC-629 added the switch
    # on the deployment, which decides for every component that sets no count of its own.
    "high-availability": ["deployment", "deployment-component"],
    "keycloak": ["project"],
    "metrics-scraper": ["component"],
    "minio-storage": ["project", "deployment"],
    "namespace-postgresql-database": ["project"],
    "namespace-redis": [],
    # RC-499: the size per volume is on the component, a deployment's own size on the
    # deployment-component layer.
    "persistent-storage": ["component", "deployment-component"],
    "platform": [],
    "postgresql-database": ["project", "deployment"],  # RC-201: connection-limit
    # RC-60: the web address is deployment-level config of this service. RC-78: the
    # certificate is overridable per component per deployment, so that layer is now an
    # API target too -- the model always accepted it, only the declaration was missing.
    "publish-on-web": ["component", "deployment", "deployment-component"],
    "redis": ["project"],
    "resource-tuning": [],
    # RC-331: enable-versioning op de projectlaag, zoals minio-storage. RC-380 zet daar de
    # grens op oude versies bij, en die staat ook per deployment.
    "seaweedfs-storage": ["project", "deployment"],
    # RC-114: the project decides for all its deployments; a component only decides
    # whether it gets the credentials. RC-401 added the deployment layer: the account is
    # per deployment, so the sender and the budget are overridable there.
    "send-email": ["project", "deployment"],
    "sleep-mode": ["project"],
    # RC-561: no config layer at all. A pod reads everything in the shared secret and in
    # its own, so there is nothing about the vault to configure in ZAD.
    "vault": [],
    # RC-558: per component, because a false positive belongs to one application.
    "web-application-firewall": ["component"],
    "temp-storage": ["component", "deployment-component"],
    # RC-142: er valt niets te kiezen -- een endpoint, een variabele, een regel. Geen
    # configblok betekent geen configroute.
    "vlam": [],
    # RC-177: de registries op het project, de verwijzing bij naam op (deployment-)component.
    "image-registries": ["project", "component", "deployment-component"],
}


def _target_of(suffix: str) -> str:
    """The layer a config route's path suffix addresses.

    ``deployment/{d}/component/{c}`` is the deployment-component layer: the only suffix with
    two names in it, so the first segment alone does not say which layer it is.
    """
    segments = suffix.split("/")
    if segments[0] == "deployment" and "component" in segments:
        return ConfigLayer.DEPLOYMENT_COMPONENT.value
    return segments[0]


class TestApiConfigCoverage:
    """Every service that carries user config is reachable via the unified endpoint
    at exactly the target(s) it declares -- measured, not assumed."""

    def test_supported_targets_match_measured_reality(self) -> None:
        from opi.api.v2.router import _supported_targets
        from opi.services.registry import SERVICES

        actual = {st.value: _supported_targets(svc) for st, svc in SERVICES.items()}
        assert actual == EXPECTED_API_TARGETS

    def test_every_config_carrying_service_is_reachable(self) -> None:
        from opi.api.v2.router import _supported_targets
        from opi.services.registry import SERVICES

        # A service that carries config editables or a config schema on some layer
        # must expose at least one API target -- otherwise its config is UI-only.
        for st, svc in SERVICES.items():
            if svc.owned_property is not None:
                continue  # owns a plain component property, not a services-list block
            has_component_layout = bool(svc.config_component_layout())
            declares_config = any(svc.config_editables(layer) or svc.config_api_fields(layer) for layer in ConfigLayer)
            if declares_config or has_component_layout:
                assert _supported_targets(svc), f"{st.value} carries config but exposes no API target"

    def test_every_supported_target_actually_has_a_route(self) -> None:
        # The pairing RC-38 makes one derivation: a target the API says it supports must
        # have a generated write route, and a generated route must be on a supported
        # target. They used to be two derivations (_accepts_config_at re-deriving the
        # form hooks, the registration loop separately requiring a model), so a service
        # with editables but no model at a layer could be advertised and not exist.
        from opi.api.v2.router import _has_config_route, _supported_targets
        from opi.server import app
        from opi.services.registry import SERVICES

        routed: dict[str, set[str]] = {st.value: set() for st in SERVICES}
        for route in app.routes:
            path = getattr(route, "path", "")
            marker = "/services/"
            if not path.startswith("/api/v2/projects/") or marker not in path or "/config/" not in path:
                continue
            service_name, _, rest = path.split(marker, 1)[1].partition("/config/")
            if service_name in routed:
                routed[service_name].add(_target_of(rest))

        for service_type, service in SERVICES.items():
            advertised = {t for t in _supported_targets(service) if _has_config_route(service, ConfigLayer(t))}
            assert routed[service_type.value] == advertised, (
                f"'{service_type.value}': routes {sorted(routed[service_type.value])} do not match the "
                f"advertised targets {sorted(advertised)}"
            )


class TestHighAvailabilityDeploymentRoute:
    """RC-629: the switch per deployment is written through the standard deployment route,
    which exists because the service has a model on that layer. No route of its own."""

    def test_the_deployment_route_is_generated(self) -> None:
        from opi.server import app

        paths = {getattr(route, "path", "") for route in app.routes}
        assert "/api/v2/projects/{project_name}/services/high-availability/config/deployment/{deployment_name}" in paths

    def test_the_body_takes_enabled_and_refuses_anything_else(self) -> None:
        from opi.services.registry import get_service
        from pydantic import ValidationError

        model = get_service(ServiceType.HIGH_AVAILABILITY).config_api_body_model(ConfigLayer.DEPLOYMENT)
        assert model is not None
        assert model.model_validate({"enabled": True}).enabled is True
        with pytest.raises(ValidationError):
            model.model_validate({"enable": True})


#: One invitation, in the shape the file stores it.
_ONE_INVITE = {"key": "eerste-geheim", "realm-roles": ["viewer"], "contact-email": "a@b.nl"}


class TestSingularConfigFacade:
    """A config list a service presents to the API as ONE entry.

    ``invite.active`` is the only one today. The switch sits on the service
    (``api_singular_lists``) and the whole implementation sits in
    ``opi/services/config_singular.py``; these tests hold the three things that make it a
    facade rather than a redesign: the storage stays a list in both directions, more than
    one entry is detected instead of hidden, and switching the marker off gives the list
    surface straight back without a schema taking part in it.
    """

    def test_the_body_model_takes_one_entry_and_the_file_keeps_a_list(self) -> None:
        from opi.services.catalog.invite.config_model import InviteConfig
        from opi.services.config_singular import singular_config_model, to_stored

        names = frozenset({"active"})
        body = singular_config_model(InviteConfig, names)(**{"default-language": "en", "active": _ONE_INVITE})
        config = to_stored(body.model_dump(by_alias=True, exclude_unset=True), names)
        assert config == {"default-language": "en", "active": [_ONE_INVITE]}

        # And that is a config the save chokepoint accepts, in the shape it always had.
        data = _project()
        data["services"].append("keycloak")
        ServiceAdapter.set_service_config(data, ServiceType.INVITE.value, ConfigLayer.PROJECT, config)
        validate_service_configs(data)
        stored = service_entry_config(next(e for e in data["services"] if service_entry_name(e) == "invite"))
        assert stored["active"] == [_ONE_INVITE]

    def test_the_old_list_shape_is_refused_instead_of_quietly_accepted(self) -> None:
        """De vorm van VOOR de gevel moet stuklopen, niet half werken.

        Toen ``active`` enkelvoudig werd (4323ebae) bleef de sandboxtest een LIJST sturen
        en kreeg 422 -- maar die suite draait alleen apart, dus dat bleef weken staan
        zonder dat iemand het zag. Deze poort kost geen cluster en loopt elke ronde mee:
        wie de oude vorm terugbrengt, of de gevel per ongeluk weer een lijst laat slikken,
        merkt het hier.
        """
        from opi.services.catalog.invite.config_model import InviteConfig
        from opi.services.config_singular import singular_config_model
        from pydantic import ValidationError

        model = singular_config_model(InviteConfig, frozenset({"active"}))
        with pytest.raises(ValidationError):
            model(**{"default-language": "en", "active": [_ONE_INVITE]})

    def test_the_facade_model_is_a_subclass_so_nothing_else_can_drift(self) -> None:
        from opi.services.catalog.invite.config_model import InviteConfig
        from opi.services.config_singular import singular_config_model

        model = singular_config_model(InviteConfig, frozenset({"active"}))
        assert issubclass(model, InviteConfig)
        assert model.model_fields["default_language"].alias == "default-language"
        # Built once, so two routes of one service share one schema in the document.
        assert model is singular_config_model(InviteConfig, frozenset({"active"}))

    def test_a_read_shows_the_one_entry_and_an_empty_list_shows_nothing(self) -> None:
        from opi.services.config_singular import to_singular

        names = frozenset({"active"})
        assert to_singular({"default-language": "nl", "active": [_ONE_INVITE]}, names) == {
            "default-language": "nl",
            "active": _ONE_INVITE,
        }
        assert to_singular({"active": []}, names)["active"] is None

    def test_more_than_one_entry_is_detected_and_not_hidden(self) -> None:
        from opi.services.config_singular import overflowing_list

        names = frozenset({"active"})
        assert overflowing_list({"active": [_ONE_INVITE]}, names) is None
        assert overflowing_list({"active": []}, names) is None
        assert overflowing_list({"active": [_ONE_INVITE, {"key": "tweede"}]}, names) == ("active", 2)

    def test_a_name_that_is_not_a_list_field_is_refused(self) -> None:
        from opi.services.catalog.invite.config_model import InviteConfig
        from opi.services.config_singular import singular_config_model

        # Same argument as ITEM_KEYS: a typo must fail, not silently leave the list
        # surface in place while everyone believes the facade is on.
        with pytest.raises(ValueError, match="has no field 'actief'"):
            singular_config_model(InviteConfig, frozenset({"actief"}))
        with pytest.raises(ValueError, match="not a list"):
            singular_config_model(InviteConfig, frozenset({"default-language"}))

    def test_switching_the_marker_off_gives_the_list_surface_back(self) -> None:
        # Reversibility, measured on the generated route rather than assumed: with the
        # marker the PUT body is the facade model, without it the config model itself.
        # Nothing on disk and nothing in the project schema takes part in either answer.
        from fastapi import APIRouter
        from opi.api.v2.router import _register_service_config_routes
        from opi.services.catalog.invite import InviteService
        from opi.services.catalog.invite.config_model import InviteConfig

        def invite_body_model() -> type:
            router = APIRouter()
            _register_service_config_routes(router)
            route = next(
                r
                for r in router.routes
                if getattr(r, "path", "") == "/projects/{project_name}/services/invite/config/project"
                and "PUT" in getattr(r, "methods", set())
            )
            return route.endpoint.__signature__.parameters["body"].annotation

        assert invite_body_model().__name__ == "InviteConfigSingular"

        original = InviteService.api_singular_lists
        try:
            InviteService.api_singular_lists = frozenset()
            assert invite_body_model() is InviteConfig
        finally:
            InviteService.api_singular_lists = original
        assert invite_body_model().__name__ == "InviteConfigSingular"

    def test_the_marker_is_the_only_declaration_of_the_facade(self) -> None:
        # No ``if service == "invite"`` anywhere: exactly one service declares it, and
        # the generic layer reads that declaration like every other catalog hook.
        from opi.services.registry import SERVICES

        declaring = {st.value for st, svc in SERVICES.items() if svc.api_singular_lists}
        assert declaring == {"invite"}
