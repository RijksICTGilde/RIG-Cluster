"""Form field for the ``high-availability`` instance count."""

from __future__ import annotations

import dataclasses

from opi.services.catalog.high_availability.editables import DEPLOYMENT_COMPONENT_INSTANCES

#: The help text of the declaration says what the range is; this adds what it costs, because
#: the number alone does not tell a reader that two instances double the requests.
DEPLOYMENT_COMPONENT_INSTANCES_FIELD = dataclasses.replace(
    DEPLOYMENT_COMPONENT_INSTANCES,
    help_text=(
        "Hoeveel instanties van dit component deze deployment draait. Twee instanties houden de "
        "applicatie in de lucht tijdens onderhoud aan een node, en kosten twee keer het geheugen en "
        "de CPU van het component en zijn sidecars. Een component met permanente opslag kan er maar "
        "een hebben."
    ),
)
