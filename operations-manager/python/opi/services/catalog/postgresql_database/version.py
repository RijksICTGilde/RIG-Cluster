"""PostgreSQL version choice: 17 or 18, locked once set.

For shared: picks the cluster. For dedicated: picks the image. See ``features/postgresql-versie-kiezen.md``.
"""

from __future__ import annotations

from typing import Any, Final

from opi.core.cluster_config import (
    CLUSTER_CONFIG,
    DEFAULT_POSTGRES_VERSION,
    SHARED_POSTGRES_CLUSTERS,
    postgres_versions_on_cluster,
)
from opi.services.catalog.base import ConfigLayer
from opi.services.catalog.config_settings import ChoiceSetting
from opi.services.project import Project
from opi.services.services_enums import ServiceType

#: Platform versions, oldest first. Cluster availability is per postgres_versions_on_cluster.
POSTGRES_VERSIONS: Final[tuple[str, ...]] = tuple(sorted(SHARED_POSTGRES_CLUSTERS, key=int))

POSTGRES_VERSION: Final = ChoiceSetting(
    path="version",
    layers=(ConfigLayer.PROJECT,),
    default=DEFAULT_POSTGRES_VERSION,
    allowed=POSTGRES_VERSIONS,
    label="PostgreSQL-versie",
    locked=(
        "De PostgreSQL-versie ligt vast zodra de database is toegevoegd. Overstappen gaat via een dump en restore."
    ),
)


def project_clusters(project_data: dict[str, Any]) -> list[str]:
    """The known clusters this project targets: its own list plus its deployments'.

    Both, because a project reaches validation from the wizard (where ``clusters`` is filled
    in before any deployment exists) as well as from the API with deployments in place. An
    unknown cluster name is another check's verdict, not this one's.
    """
    named = [*(project_data.get("clusters") or ())]
    named += [
        deployment.get("cluster")
        for deployment in project_data.get("deployments") or ()
        if isinstance(deployment, dict)
    ]
    seen = {name for name in named if isinstance(name, str) and name in CLUSTER_CONFIG}
    return sorted(seen)


def validate_postgres_version(project_data: dict[str, Any]) -> list[str]:
    """Whether every cluster runs the version a shared database asks for.

    Not checked for a dedicated cluster: it needs no shared server.
    """
    from opi.services.postgres_scope import postgres_version, project_uses_dedicated_postgres

    if project_uses_dedicated_postgres(project_data):
        return []
    version = postgres_version(project_data)
    return [
        f"PostgreSQL {version} is op cluster '{cluster}' nog niet beschikbaar"
        for cluster in project_clusters(project_data)
        if version not in postgres_versions_on_cluster(cluster)
    ]


def validate_dedicated_postgres_image(project_data: dict[str, Any]) -> list[str]:
    """For a dedicated cluster with both ``image`` and ``version``: check if they agree on major."""
    from opi.services.catalog.shared.postgres import postgres_image_major
    from opi.services.postgres_scope import postgres_version, project_uses_dedicated_postgres

    if not project_uses_dedicated_postgres(project_data):
        return []
    config = Project(project_data).service_config(ServiceType.POSTGRESQL_DATABASE.value)
    if not isinstance(config, dict) or not config.get("image") or not config.get("version"):
        return []
    major = postgres_image_major(str(config["image"]))
    version = postgres_version(project_data)
    if major is None or major == version:
        return []
    return [
        f"image '{config['image']}' is PostgreSQL {major}, en version staat op {version}: "
        f"laat image weg, of noem dezelfde versie"
    ]
