"""Which PostgreSQL major version a project's shared database runs on.

Each version has its own shared CNPG cluster, so the choice decides where the database,
its role and its grants are created, and which host ends up in the tenant secret. A
project file that names no version is on 17: that is what every project had before the
choice existed, which is why 17 is the default and not the newest.

The version is fixed once the service is in the project file: moving over requires data
migration (dump and restore). ``locked`` is what refuses the change, on every road into a
project file.

The version Literal itself is ``PostgresVersion`` in ``core.cluster_config``, next to the
list of shared servers per cluster, because that is where the host per version is read.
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


def shared_database_stands(form_data: dict[str, Any]) -> bool:
    """Whether the database already stood when this form opened.

    Judged on ``existing_services``, the services as they were when the flow started (set by
    ``router_detail_edit``): ``edit_mode`` cannot tell ADDING the service from editing it,
    because every modal route renders with ``edit_mode=True``. Absent, as in the create
    wizard, means the database is being added.
    """
    return ServiceType.POSTGRESQL_DATABASE.value in (form_data.get("existing_services") or [])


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
    """Whether every cluster this project targets runs the version its database asks for.

    The refusal that counts, on every road into a project file: the wizard hides the option
    on a cluster without it, but the API and a hand-edited file pass no form field at all.
    """
    from opi.services.postgres_scope import postgres_version

    version = postgres_version(project_data)
    return [
        f"PostgreSQL {version} is op cluster '{cluster}' nog niet beschikbaar"
        for cluster in project_clusters(project_data)
        if version not in postgres_versions_on_cluster(cluster)
    ]
