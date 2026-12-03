"""Visualizers for the postgresql-database service (project-level config).

One EditableVisualizer per editable. The ``schemas`` sequence renders each extra schema
as a card with its postfix, description and a mark-for-deletion toggle. The help text
spells out both what the postfix becomes (the full schema name) and which variable it
produces, so a consumer does not have to guess the generated name.
"""

from __future__ import annotations

import dataclasses

from opi.forms.editables.editable import WidgetType
from opi.forms.visualizers.config_setting_fields import setting_field
from opi.forms.visualizers.visualizer import EditableVisualizer
from opi.services.catalog.base import ConfigLayer
from opi.services.catalog.postgresql_database.connection_limit import CONNECTION_LIMIT
from opi.services.catalog.postgresql_database.editables import (
    SCHEMA_DESCRIPTION_EDITABLE,
    SCHEMA_MARKED_EDITABLE,
    SCHEMA_POSTFIX_EDITABLE,
    SCHEMAS_EDITABLE,
)
from opi.services.catalog.postgresql_database.version import POSTGRES_VERSION, shared_database_stands
from opi.services.services_enums import ServiceType

SCHEMA_POSTFIX = EditableVisualizer(
    editable=SCHEMA_POSTFIX_EDITABLE,
    widget=WidgetType.TEXT,
    label="Postfix",
    help_text=(
        "Korte naam voor het schema. De volledige schemanaam wordt "
        "{project}_{deployment}_{postfix}, en er komt een variabele DATABASE_SCHEMA_{POSTFIX} "
        "(hoofdletters) beschikbaar in de pod. Alleen kleine letters, cijfers en underscores, "
        "beginnend met een letter."
    ),
)

SCHEMA_DESCRIPTION = EditableVisualizer(
    editable=SCHEMA_DESCRIPTION_EDITABLE,
    widget=WidgetType.TEXT,
    label="Omschrijving",
    help_text="Waar dit schema voor gebruikt wordt. Alleen ter documentatie.",
)

SCHEMA_MARKED = EditableVisualizer(
    editable=SCHEMA_MARKED_EDITABLE,
    widget=WidgetType.CHECKBOX,
    label="Markeer voor verwijdering",
    # Not in the create wizard: there a schema is being INVENTED, and the question whether to
    # stop managing it makes no sense then, you simply leave the schema out. The field is about
    # a schema that ALREADY exists, which is exactly the editing case.
    only_when_editing=True,
    help_text=(
        "Aangevinkt stopt het beheer van dit schema en verbergt zijn variabele, maar het schema "
        "en zijn data blijven in de database staan. Verwijderen gebeurt nooit automatisch."
    ),
)

POSTGRESQL_SCHEMAS = EditableVisualizer(
    editable=SCHEMAS_EDITABLE,
    widget=WidgetType.SEQUENCE,
    label="Extra schema's",
    help_text=(
        "Naast het standaardschema kan een deployment extra schema's in dezelfde database hebben. "
        "Ze zijn project-breed: elke deployment krijgt dezelfde schema's in zijn eigen database."
    ),
    children=[SCHEMA_POSTFIX, SCHEMA_DESCRIPTION, SCHEMA_MARKED],
)

POSTGRESQL_SCHEMAS_VISUALIZERS = [POSTGRESQL_SCHEMAS]

# No prefill through the editable default: the preselect is the FIRST option of
# PostgresVersionOptionsProvider, which offers the newest version while the database is
# being added and only the standing one once it exists.
_VERSION_FIELD = setting_field(
    POSTGRES_VERSION,
    ServiceType.POSTGRESQL_DATABASE,
    ConfigLayer.PROJECT,
    widget=WidgetType.SELECT,
    values_provider="PostgresVersionOptionsProvider",
    inherits=True,
    description=(
        "Op welke gedeelde server je database komt. Een nieuwe database krijgt de nieuwste versie die "
        "je clusters aanbieden, en de keuze ligt daarna vast: overstappen gaat via een dump en restore."
    ),
)

# ``hidden_without_options`` is how the field disappears for a dedicated cluster (scope:
# project), where the version follows from the image and the config model forbids the key.
# Read-only once the database stands, so the processor skips it and the stored version (or its
# absence, which means 17) stays as it was. Not ``readonly_on_edit``: adding the database to an
# existing project also runs in a modal, with edit_mode=True, and the choice is made there.
POSTGRES_VERSION_FIELD = dataclasses.replace(
    _VERSION_FIELD,
    editable=dataclasses.replace(_VERSION_FIELD.editable, hidden_without_options=True),
    readonly_when=shared_database_stands,
)

CONNECTION_LIMIT_FIELD = setting_field(
    CONNECTION_LIMIT,
    ServiceType.POSTGRESQL_DATABASE,
    ConfigLayer.PROJECT,
    widget=WidgetType.SELECT,
    values_provider="ConnectionLimitOptionsProvider",
    inherits=True,
)

# No virtualize: the per-deployment modal targets one deployment, like cross-domain-access.
DEPLOYMENT_CONNECTION_LIMIT_FIELD = setting_field(
    CONNECTION_LIMIT,
    ServiceType.POSTGRESQL_DATABASE,
    ConfigLayer.DEPLOYMENT,
    widget=WidgetType.SELECT,
    values_provider="DeploymentConnectionLimitOptionsProvider",
    virtualize=None,
    inherits=True,
)
