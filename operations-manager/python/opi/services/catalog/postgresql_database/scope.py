"""Shared or a dedicated cluster: ``POSTGRES_SCOPE`` and its helper function.

Defaults to ``shared``. See ``features/postgresql-scope-and-schemas.md``.
"""

from __future__ import annotations

from typing import Any, Final

from opi.services.catalog.base import ConfigLayer
from opi.services.catalog.config_settings import ChoiceSetting
from opi.services.services_enums import ServiceType

POSTGRES_SCOPE: Final = ChoiceSetting(
    path="scope",
    layers=(ConfigLayer.PROJECT,),
    default="shared",
    allowed=("shared", "project"),
    label="Soort database",
    locked=(
        "Of de database gedeeld is of een eigen cluster, ligt vast zodra de database is toegevoegd. "
        "Overstappen gaat via een migratie."
    ),
)


def postgres_database_stands(form_data: dict[str, Any]) -> bool:
    """Whether the database was present when this form opened."""
    return ServiceType.POSTGRESQL_DATABASE.value in (form_data.get("existing_services") or [])
