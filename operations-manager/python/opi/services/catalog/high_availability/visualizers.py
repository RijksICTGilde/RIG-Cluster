"""Form fields for the ``high-availability`` service."""

from __future__ import annotations

import dataclasses

from opi.forms.editables.editable import WidgetType
from opi.forms.visualizers.visualizer import EditableVisualizer
from opi.services.catalog.high_availability.editables import (
    DEPLOYMENT_COMPONENT_INSTANCES,
    DEPLOYMENT_ENABLED_EDITABLE,
)

#: The help text of the declaration says what the range is; this adds what it costs, because
#: the number alone does not tell a reader that two instances double the requests.
DEPLOYMENT_COMPONENT_INSTANCES_FIELD = dataclasses.replace(
    DEPLOYMENT_COMPONENT_INSTANCES,
    help_text=(
        "Hoeveel instanties van dit component deze deployment draait. Leeg volgt de schakelaar "
        "van de deployment, een waarde hier wint daarvan. Twee instanties houden de applicatie in "
        "de lucht tijdens onderhoud aan een node, en kosten twee keer het geheugen en de CPU van "
        "het component en zijn sidecars. Een component met permanente opslag kan er maar een hebben."
    ),
)

DEPLOYMENT_ENABLED_FIELD = EditableVisualizer(
    editable=DEPLOYMENT_ENABLED_EDITABLE,
    widget=WidgetType.CHECKBOX,
    label="Hoge beschikbaarheid",
    help_text=(
        "Aan: elk component van deze deployment dat het kan draait twee instanties, verdeeld over "
        "nodes; een component met permanente opslag blijft op een, en een component met een eigen "
        "aantal houdt dat aantal."
    ),
)
