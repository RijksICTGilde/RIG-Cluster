"""The vault is ticked per component (RC-557), and it is off until somebody ticks it.

Three things follow one selection, and they have to follow it together: the init container
that fetches the keys, the read-only mount of each key, and the egress rule towards
OpenBao. The rule is measured where the framework reads the selection
(``collect_manifest_contributions``) rather than on the service's own hook, because the
hook does not know about the tick: the framework decides which components to ask.

The egress rule has its own measurements in ``tests/test_vault_podspec.py``, next to the
rest of the podspec.
"""

from __future__ import annotations

from typing import Any

from opi.core.config import settings
from opi.manager.project.manifests.contributions import collect_manifest_contributions
from opi.services.catalog.base import ManifestContext
from opi.services.catalog.vault import INIT_CONTAINER_NAME
from opi.services.registry import get_service
from opi.services.schema_migration import migrate_to_latest, vault_keys_out_of_the_deployment, vault_per_component
from opi.services.services_enums import ServiceType

CLUSTER = "sandboxed-local"
VAULT = ServiceType.VAULT.value


def _project(ticked: tuple[str, ...], keys: tuple[str, ...] = ("STRIPE_KEY",)) -> dict[str, Any]:
    """A vault project, with *keys* in the deployment's config as a 2.21 file still has."""
    return {
        "name": "sample",
        "services": [VAULT],
        "components": [{"name": name, "services": [VAULT] if name in ticked else []} for name in ("app", "worker")],
        "deployments": [
            {
                "name": "dep",
                "cluster": CLUSTER,
                "namespace": "sample",
                "components": [{"reference": "app"}, {"reference": "worker"}],
                "services": [{"name": VAULT, "config": {"keys": list(keys)}}],
            }
        ],
    }


def _contributions(project: dict[str, Any], component: str) -> list[Any]:
    """What every service contributes for one component, selection included."""
    ctx = ManifestContext(
        deployment_name="dep",
        project_data=project,
        unique_name=f"dep-{component}",
        cluster=CLUSTER,
        get_secret=lambda *args: None,
        component_def={"name": component},
    )
    definition = next(c for c in project["components"] if c["name"] == component)
    return collect_manifest_contributions(
        ctx,
        component_services=[str(entry) for entry in definition.get("services", [])],
        project_services=[VAULT],
    )


def _vault_parts(project: dict[str, Any], component: str) -> tuple[list[str], list[str], dict[str, str]]:
    """The init containers, the mount paths and the env vars of one component."""
    init: list[str] = []
    mounts: list[str] = []
    env: dict[str, str] = {}
    for contribution in _contributions(project, component):
        init.extend(contribution.init_containers)
        mounts.extend(mount.mount_path for mount in contribution.volume_mounts)
        env.update(contribution.env_vars)
    return init, mounts, env


class TestAComponentWithoutTheTickGetsNothing:
    def test_no_init_container(self) -> None:
        init, _, _ = _vault_parts(_project(ticked=("app",)), "worker")
        assert INIT_CONTAINER_NAME not in init

    def test_no_mount_and_no_env_var(self) -> None:
        _, mounts, env = _vault_parts(_project(ticked=("app",)), "worker")
        assert mounts == []
        assert env == {}


class TestAComponentWithTheTickGetsAllThree:
    def test_the_init_container_and_the_secrets_mount(self) -> None:
        init, mounts, env = _vault_parts(_project(ticked=("app",)), "app")
        assert init == [INIT_CONTAINER_NAME]
        assert mounts == [settings.OPENBAO_SECRETS_PATH]
        assert env

    def test_both_ticked_components_get_it(self) -> None:
        project = _project(ticked=("app", "worker"))
        for component in ("app", "worker"):
            init, mounts, _ = _vault_parts(project, component)
            assert init == [INIT_CONTAINER_NAME]
            assert mounts == [settings.OPENBAO_SECRETS_PATH]


class TestTheKeysAreNoLongerInTheProjectFile:
    """RC-561: a pod reads everything in the shared secret and in its own, so the key list
    had nothing left to say and the migration takes it out."""

    def test_the_migration_drops_the_field_and_the_entry(self) -> None:
        project = _project(ticked=("app",))
        project["schema-version"] = "2.21"

        migrated, changed = migrate_to_latest(project)

        assert changed is True
        assert migrated["deployments"][0]["services"] == []

    def test_a_ticked_component_still_gets_the_init_container_afterwards(self) -> None:
        project = _project(ticked=("app",))
        project["schema-version"] = "2.21"

        migrated, _ = migrate_to_latest(project)

        init, mounts, _ = _vault_parts(migrated, "app")
        assert init == [INIT_CONTAINER_NAME]
        assert mounts == [settings.OPENBAO_SECRETS_PATH]

    def test_a_second_run_changes_nothing(self) -> None:
        project = _project(ticked=("app",))
        vault_keys_out_of_the_deployment(project)

        assert vault_keys_out_of_the_deployment(project) is False

    def test_another_services_entry_on_the_deployment_is_left_alone(self) -> None:
        project = _project(ticked=("app",))
        project["deployments"][0]["services"].append({"name": "keycloak", "config": {"template": "x"}})

        assert vault_keys_out_of_the_deployment(project) is True
        assert [entry["name"] for entry in project["deployments"][0]["services"]] == ["keycloak"]


class TestTheTickIsOfferedAndStartsOff:
    def test_the_picker_offers_the_vault(self) -> None:
        from opi.forms.visualizers.providers import FilteredServiceOptionsProvider

        offered = [option["value"] for option in FilteredServiceOptionsProvider([VAULT]).get_options()]
        assert offered == [VAULT]

    def test_the_component_services_field_has_no_default(self) -> None:
        """Off until somebody ticks it: a default would switch it on for every component."""
        from opi.forms.editables.fields.components import COMPONENT_SERVICES_EDITABLE

        assert COMPONENT_SERVICES_EDITABLE.default is None

    def test_a_fresh_component_does_not_carry_it(self) -> None:
        project = _project(ticked=())
        init, _, _ = _vault_parts(project, "app")
        assert init == []


class TestTheMigrationKeepsTodaysBehaviour:
    """A project that ran before the tick existed read its keys on every component of the
    deployment, so those components are ticked and nobody loses a key."""

    def test_the_components_of_a_deployment_with_keys_are_ticked(self) -> None:
        project = _project(ticked=())

        assert vault_per_component(project) is True
        assert [component["services"] for component in project["components"]] == [[VAULT], [VAULT]]

    def test_a_second_run_changes_nothing(self) -> None:
        project = _project(ticked=())
        vault_per_component(project)

        assert vault_per_component(project) is False

    def test_a_project_without_the_service_is_left_alone(self) -> None:
        project = _project(ticked=())
        project["services"] = []

        assert vault_per_component(project) is False
        assert [component["services"] for component in project["components"]] == [[], []]

    def test_a_deployment_without_keys_ticks_nothing(self) -> None:
        project = _project(ticked=(), keys=())
        project["deployments"][0]["services"] = [{"name": VAULT, "config": {"keys": []}}]

        assert vault_per_component(project) is False

    def test_a_component_outside_the_deployment_is_not_ticked(self) -> None:
        project = _project(ticked=())
        project["deployments"][0]["components"] = [{"reference": "app"}]

        vault_per_component(project)

        assert [component["services"] for component in project["components"]] == [[VAULT], []]

    def test_an_empty_services_key_is_not_a_crash(self) -> None:
        """The step runs before schema validation, so ``services:`` can arrive as None."""
        project = _project(ticked=())
        project["components"][0]["services"] = None

        assert vault_per_component(project) is True
        assert project["components"][0]["services"] == [VAULT]

    def test_the_chain_reaches_it_and_the_component_keeps_reading(self) -> None:
        """Through ``migrate_to_latest``, which is the only way a stored file gets here."""
        project = _project(ticked=())
        project["schema-version"] = "2.20"

        migrated, changed = migrate_to_latest(project)

        assert changed is True
        init, mounts, _ = _vault_parts(migrated, "app")
        assert init == [INIT_CONTAINER_NAME]
        assert mounts == [settings.OPENBAO_SECRETS_PATH]


class TestTheApiBindsOnlyTheNamedComponents:
    """``POST /api/v2/projects/{project}/services`` with ``components`` went through the
    same writer before this change, but it only MEANT something once the tick existed."""

    def test_only_the_named_component_carries_the_service(self) -> None:
        from opi.services.services import ServiceAdapter

        project = _project(ticked=())
        project["services"] = []

        ServiceAdapter.add_services_to_project(project, [VAULT], ["app"])

        assert [component["services"] for component in project["components"]] == [[VAULT], []]
        init, _, _ = _vault_parts(project, "worker")
        assert init == []


class TestTheServiceDeclaresTheTick:
    def test_the_vault_is_selectable_per_component(self) -> None:
        assert get_service(ServiceType.VAULT).definition.selectable_per_component is True
