"""persistent-storage service (component-level: mount volumes into a component).

Self-contained service package: behaviour here, editables in ``editables.py``,
visualizers in ``visualizers.py``, committed schema fragment beside them. The config
shape (a list of mount specs) is shared with temp-storage and lives in
``catalog/shared/storage.py``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

from opi.services.catalog.base import ConfigLayer, PodShapeAnswer, PodShapeContext, Service
from opi.services.catalog.persistent_storage.editables import (
    DEPLOYMENT_COMP_PERSISTENT_STORAGE_SEQUENCE_EDITABLE,
    PERSISTENT_STORAGE_SEQUENCE_EDITABLE,
)
from opi.services.catalog.persistent_storage.variables import PersistentStorageVariables
from opi.services.catalog.shared.backups import BackupsPageMixin
from opi.services.catalog.shared.storage import DEFAULT_STORAGE_SIZE, StorageConfig
from opi.services.catalog.shared.storage_service import StorageSizeServiceMixin
from opi.services.services import ServiceDefinition
from opi.services.services_enums import CleanupStrategy, ManagerKey, ServiceType

if TYPE_CHECKING:
    from opi.forms.editables.editable import Editable
    from opi.forms.layout import LayoutChild
    from opi.forms.visualizers.visualizer import EditableVisualizer


class PersistentStorageService(StorageSizeServiceMixin, BackupsPageMixin, Service):
    service_type = ServiceType.PERSISTENT_STORAGE
    definition = ServiceDefinition(
        name="Permanente opslag",
        description="Gegevens blijven bewaard tijdens de levenscyclus van de applicatie",
        help_template="persistent_storage/help.md",
        icon="server",
        color="bruin",
        backup_label="pvc",
        # The same as temp-storage: a starting value, not an estimate. A PVC can grow but not
        # shrink, so starting too large costs more than starting too small.
        storage_config={"name": "data", "type": "persistent", "size": DEFAULT_STORAGE_SIZE, "mount-path": "/data"},
        variables=[var.value for var in PersistentStorageVariables],
        cleanup_strategy=CleanupStrategy.DEFERRED,
    )
    cleanup_manager_key = ManagerKey.PVC
    config_model = StorageConfig
    config_schema_version = "1.0"
    # The size override per volume is a caller's setting, so this layer gets a route.
    config_api_write_layers: ClassVar[frozenset[ConfigLayer]] = frozenset({ConfigLayer.DEPLOYMENT_COMPONENT})
    # May enrol itself: the mounts live on the component; the project layer holds
    # no storage decision.
    allows_implicit_project_selection = True
    config_component_order = 10

    # Component-level service: hooks a storage-mounts sequence into the component form.
    # Its config is a LIST of {name, size, mount-path} entries (StorageConfig is a
    # RootModel), so config_api_fields is not a flat field set -- left default.

    def config_editables(self, layer: ConfigLayer) -> list[Editable]:
        if layer is ConfigLayer.COMPONENT:
            return [PERSISTENT_STORAGE_SEQUENCE_EDITABLE]
        if layer is ConfigLayer.DEPLOYMENT_COMPONENT:
            return [DEPLOYMENT_COMP_PERSISTENT_STORAGE_SEQUENCE_EDITABLE]
        return []

    def pod_shape(self, ctx: PodShapeContext) -> list[PodShapeAnswer]:
        """A component with a persistent volume runs one pod while the cluster is RWO.

        A ``ReadWriteOnce`` volume attaches to one node, so a second pod wedges on
        multi-attach; the answer is read from the cluster configuration and not from a
        cluster name, so a cluster offering RWX gets high availability with storage without
        a code change. The storage service is the one that knows this, which is why the
        rule lives here and not in the service that asks for the second pod.
        """
        from opi.core.cluster_config import get_storage_access_modes
        from opi.services.catalog.shared.storage_size import component_mounts

        if not any(service is self.service_type for _, service, _ in component_mounts(ctx.component)):
            return []
        try:
            access_modes = get_storage_access_modes(ctx.cluster)
        except ValueError:
            # An unknown cluster is judged elsewhere; the safe shape here is the single pod.
            access_modes = ["ReadWriteOnce"]
        if "ReadWriteMany" in access_modes:
            return []
        return [
            PodShapeAnswer.single_pod(
                self.service_type,
                "een permanent volume op dit cluster kan maar aan een pod tegelijk hangen",
            )
        ]

    def validate_project_change(
        self, previous: dict[str, Any], project_data: dict[str, Any], *, approval_decision: bool = False
    ) -> list[str]:
        """A persistent volume may not get smaller; Kubernetes refuses it and the sync fails."""
        from opi.services.catalog.shared.storage_size import refused_shrinks

        return refused_shrinks(previous, project_data, approval_decision=approval_decision)

    def config_deployment_component_visualizers(self) -> list[EditableVisualizer]:
        from opi.services.catalog.persistent_storage.visualizers import DEPLOYMENT_COMP_PERSISTENT_STORAGE_SEQUENCE

        return [DEPLOYMENT_COMP_PERSISTENT_STORAGE_SEQUENCE]

    def config_component_visualizers(self) -> list[EditableVisualizer]:
        from opi.services.catalog.persistent_storage.visualizers import PERSISTENT_STORAGE_SEQUENCE

        return [PERSISTENT_STORAGE_SEQUENCE]

    def config_component_layout(self) -> list[LayoutChild]:
        from opi.forms.layout import Sequence

        return [Sequence(field_name=f"services{{{self.service_type.value}}}/config")]
