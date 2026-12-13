"""How many pods a component runs, and how they are replaced (RC-587).

The derivation is one function for both callers (the manifest build and the save check),
so these tests measure it directly instead of through a rendered manifest. Two halves:

* the count and the strategy per situation -- sleeping, waking, switched off, disabled,
  high availability on, and both at once;
* the conflict, refused at save time in both directions, because one service asking for a
  second pod while another cannot have one is a project file nobody can roll out.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from opi.services.catalog.base import DeploymentManifestContext, PodShapeContext
from opi.services.catalog.deployment_shutdown.state import shut_down
from opi.services.catalog.high_availability import HighAvailabilityService
from opi.services.catalog.high_availability.instances import deployment_component_instances
from opi.services.catalog.persistent_storage import PersistentStorageService
from opi.services.catalog.sleep_mode.state import STATE_SLEEPING, STATE_WAKING, SleepState, write
from opi.services.pod_shape import (
    STRATEGY_RECREATE,
    STRATEGY_ROLLING_UPDATE,
    PodShape,
    derive_pod_shape,
    pod_shape_conflicts,
)
from opi.services.project_schema import ProjectIntegrityError
from opi.services.project_validation import validate_project_structure

#: As a project file stores it: the ``type`` is added back by the extractor, and a
#: stored one is a field persistent-storage does not accept.
PERSISTENT_MOUNT = {"name": "data", "size": "1Gi", "mount-path": "/data"}


def _project(*, instances: int | None = None, persistent: bool = False, disabled: bool = False) -> dict[str, Any]:
    services: list[Any] = ["publish-on-web", "sleep-mode"]
    component_services: list[Any] = ["publish-on-web"]
    if persistent:
        services.append("persistent-storage")
        component_services.append({"persistent-storage": {"config": [PERSISTENT_MOUNT]}})
    if instances is not None:
        services.append("high-availability")

    entry: dict[str, Any] = {"reference": "web", "image": "ghcr.io/org/web:1"}
    if instances is not None:
        entry["services"] = {"high-availability": {"config": {"instances": instances}}}
    if disabled:
        entry["disabled"] = True

    return {
        "name": "proj",
        "services": services,
        "components": [{"name": "web", "type": "single", "services": component_services}],
        "deployments": [
            {
                "name": "productie",
                "cluster": "odcn-production",
                "namespace": "proj",
                "components": [entry],
            }
        ],
    }


def _shape(project_data: dict[str, Any]) -> PodShape:
    deployment = project_data["deployments"][0]
    entry = deployment["components"][0]
    return derive_pod_shape(project_data, deployment, entry, disabled=bool(entry.get("disabled")))


def _count_and_strategy(project_data: dict[str, Any]) -> tuple[int, str]:
    shape = _shape(project_data)
    return shape.replicas, shape.strategy


class TestTheCount:
    def test_without_the_service_a_component_runs_one_pod(self) -> None:
        assert _count_and_strategy(_project()) == (1, STRATEGY_ROLLING_UPDATE)

    def test_high_availability_asks_for_its_instances(self) -> None:
        assert _count_and_strategy(_project(instances=2)) == (2, STRATEGY_ROLLING_UPDATE)

    def test_one_instance_is_the_same_shape_as_no_service_at_all(self) -> None:
        """So a project that selects the service and leaves the count at 1 renders
        byte-identical manifests."""
        assert _shape(_project(instances=1)) == _shape(_project())

    def test_a_disabled_component_runs_nothing(self) -> None:
        assert _shape(_project(instances=2, disabled=True)).replicas == 0

    def test_a_sleeping_deployment_runs_nothing(self) -> None:
        project_data = _project(instances=2)
        write(project_data, "productie", SleepState(state=STATE_SLEEPING, expires_at="2026-08-05T12:00:00+00:00"))
        assert _shape(project_data).replicas == 0

    def test_a_waking_deployment_comes_back_on_its_own_count(self) -> None:
        """A wake is finished at the first Ready pod, so two is the state it heads for."""
        project_data = _project(instances=2)
        write(project_data, "productie", SleepState(state=STATE_WAKING, expires_at="2026-08-05T12:00:00+00:00"))
        assert _shape(project_data).replicas == 2

    def test_a_switched_off_deployment_runs_nothing(self) -> None:
        project_data = _project(instances=2)
        shut_down(project_data, "productie", reason="onderhoud", by="iemand@example.com")
        assert _shape(project_data).replicas == 0


class TestTheStrategy:
    def test_a_persistent_volume_forces_recreate_and_one_pod(self) -> None:
        assert _count_and_strategy(_project(persistent=True)) == (1, STRATEGY_RECREATE)

    def test_a_single_pod_wins_over_a_higher_count(self) -> None:
        """A project file that already holds the conflict renders with one pod: two pods on
        a ReadWriteOnce volume wedge on multi-attach."""
        assert _count_and_strategy(_project(instances=2, persistent=True)) == (1, STRATEGY_RECREATE)

    def test_a_component_held_at_zero_keeps_the_strategy_its_volumes_allow(self) -> None:
        """The strategy says how it comes BACK, so it does not depend on the count."""
        project_data = _project(persistent=True)
        write(project_data, "productie", SleepState(state=STATE_SLEEPING, expires_at="2026-08-05T12:00:00+00:00"))
        assert _count_and_strategy(project_data) == (0, STRATEGY_RECREATE)


class TestTheConflict:
    def test_no_conflict_without_both_sides(self) -> None:
        assert pod_shape_conflicts(_project(instances=2)) == []
        assert pod_shape_conflicts(_project(persistent=True)) == []

    def test_sleep_next_to_high_availability_is_no_conflict(self) -> None:
        """Off wins on purpose; it says nothing about the count the deployment heads for."""
        project_data = _project(instances=2)
        write(project_data, "productie", SleepState(state=STATE_SLEEPING, expires_at="2026-08-05T12:00:00+00:00"))
        assert pod_shape_conflicts(project_data) == []

    def test_both_sides_name_both_reasons(self) -> None:
        messages = pod_shape_conflicts(_project(instances=2, persistent=True))
        assert len(messages) == 1
        assert "high-availability" in messages[0]
        assert "persistent-storage" in messages[0]
        assert "een pod tegelijk" in messages[0]

    @pytest.mark.asyncio
    async def test_the_save_is_refused(self) -> None:
        """Whichever way round the two arrive, the same rule refuses the write, so the
        wizard, the modal, the config API and a file out of the projects repo all get it."""
        with pytest.raises(ProjectIntegrityError, match="verdraagt geen tweede pod"):
            await validate_project_structure(_project(instances=2, persistent=True))


class TestTheBound:
    """A count outside 1 to 2 is refused as a readable reason, on every write path.

    The bound is the only gate this service has (there is no approval), and the conflict
    check READS the count, so a value outside the declaration has to be refused before
    that read instead of escaping the save as a ``SettingError``.
    """

    @pytest.mark.parametrize("instances", [0, 3])
    @pytest.mark.asyncio
    async def test_a_count_outside_the_declaration_is_refused(self, instances: int) -> None:
        with pytest.raises(ProjectIntegrityError, match="'instances' moet tussen 1 en 2 liggen"):
            await validate_project_structure(_project(instances=instances))

    @pytest.mark.asyncio
    async def test_the_bound_is_refused_before_the_conflict_is_read(self) -> None:
        """Both wrong at once: the bound comes first, because reading the count is what
        the conflict check does."""
        with pytest.raises(ProjectIntegrityError, match="'instances' moet tussen 1 en 2 liggen"):
            await validate_project_structure(_project(instances=3, persistent=True))


class TestPersistentStorageAnswer:
    """``PersistentStorageService.pod_shape`` reads the access mode from the cluster, not
    from a cluster name, so a cluster with RWX gets high availability with storage without
    a code change (plan, "Staging en productie")."""

    def _ctx(self, *, cluster: str = "odcn-production", persistent: bool = True) -> PodShapeContext:
        project_data = _project(persistent=persistent)
        deployment = project_data["deployments"][0]
        deployment["cluster"] = cluster
        entry = deployment["components"][0]
        component = project_data["components"][0]
        return PodShapeContext(
            project_data=project_data, deployment=deployment, deployment_component=entry, component=component
        )

    def test_a_component_without_a_mount_asks_nothing(self) -> None:
        assert PersistentStorageService().pod_shape(self._ctx(persistent=False)) == []

    def test_a_readwriteonce_cluster_tolerates_no_second_pod(self) -> None:
        answers = PersistentStorageService().pod_shape(self._ctx())
        assert len(answers) == 1
        assert answers[0].single_pod_reason is not None

    def test_a_readwritemany_cluster_asks_nothing(self) -> None:
        with patch("opi.core.cluster_config.get_storage_access_modes", return_value=["ReadWriteOnce", "ReadWriteMany"]):
            assert PersistentStorageService().pod_shape(self._ctx()) == []

    def test_an_unknown_cluster_falls_back_to_a_single_pod(self) -> None:
        """Judged elsewhere as an invalid cluster; the safe shape here is still one pod."""
        with patch("opi.core.cluster_config.get_storage_access_modes", side_effect=ValueError("unknown cluster")):
            answers = PersistentStorageService().pod_shape(self._ctx(cluster="geen-bestaand-cluster"))
        assert len(answers) == 1
        assert answers[0].single_pod_reason is not None


class TestDeploymentComponentInstances:
    """``deployment_component_instances`` reads both shapes a deployment-component's
    ``services`` block takes: the map keyed by service name, and the service-entry list."""

    def test_without_the_service_the_default_is_one(self) -> None:
        assert deployment_component_instances({"reference": "web"}) == 1

    def test_the_map_form(self) -> None:
        entry = {"reference": "web", "services": {"high-availability": {"config": {"instances": 2}}}}
        assert deployment_component_instances(entry) == 2

    def test_the_list_form(self) -> None:
        entry = {
            "reference": "web",
            "services": [{"name": "high-availability", "config": {"instances": 2}}],
        }
        assert deployment_component_instances(entry) == 2


class TestThePodDisruptionBudget:
    """Which components get a PDB: the ones that really run more than one pod.

    The loop reads the same two skips as the manifest build, so a component without a
    Deployment (no image) or with zero replicas (disabled) gets no budget selecting
    nothing.
    """

    def _specs(self, project_data: dict[str, Any]) -> list[Any]:
        ctx = DeploymentManifestContext(
            project_name="proj",
            project_data=project_data,
            deployment=project_data["deployments"][0],
            cluster="odcn-production",
            namespace="rig-prd-proj",
        )
        return HighAvailabilityService().contribute_deployment_manifests(ctx)

    def test_two_instances_get_one_budget(self) -> None:
        specs = self._specs(_project(instances=2))
        assert [spec.filename for spec in specs] == ["productie-high-availability-web-pdb"]

    def test_one_instance_gets_none(self) -> None:
        assert self._specs(_project(instances=1)) == []

    def test_a_component_without_an_image_gets_none(self) -> None:
        project_data = _project(instances=2)
        del project_data["deployments"][0]["components"][0]["image"]
        assert self._specs(project_data) == []

    def test_a_component_disabled_in_its_definition_gets_none(self) -> None:
        project_data = _project(instances=2)
        project_data["components"][0]["disabled"] = True
        assert self._specs(project_data) == []
