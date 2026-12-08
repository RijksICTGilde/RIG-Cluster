"""Visualizers for the web-application-firewall service (component-level config).

Co-located with the service; consumed by the component-form aggregation via
``config_component_visualizers()``.
"""

from __future__ import annotations

from opi.forms.editables.editable import WidgetType
from opi.forms.visualizers.visualizer import EditableVisualizer
from opi.services.catalog.web_application_firewall.editables import (
    WAF_DISABLED_RULES_EDITABLE,
    WAF_MODE_EDITABLE,
    WAF_RATE_LIMIT_EDITABLE,
)

WAF_MODE = EditableVisualizer(
    editable=WAF_MODE_EDITABLE,
    widget=WidgetType.SELECT,
    label="Modus",
    description=(
        "Detect logt treffers maar laat alle verzoeken door. Block antwoordt met een 403. "
        "Begin altijd in detect, lees de log, en zet block pas aan als je geen treffers op je "
        "eigen verkeer ziet. Leeg laten betekent detect."
    ),
)

WAF_DISABLED_RULES = EditableVisualizer(
    editable=WAF_DISABLED_RULES_EDITABLE,
    widget=WidgetType.TEXT,
    label="Uitgezette regels",
    description=(
        "Regelnummers die voor dit component niet gelden, gescheiden door komma's. Elke treffer "
        "in de log noemt zijn regelnummer: zie je er een op verkeer dat gewoon mag, zet dat "
        "nummer hier."
    ),
)

WAF_RATE_LIMIT = EditableVisualizer(
    editable=WAF_RATE_LIMIT_EDITABLE,
    widget=WidgetType.TEXT,
    label="Verzoeken per seconde",
    description=(
        "Hoeveel verzoeken per seconde een bezoeker mag doen, geteld per IP-adres. Leeg laten "
        "gebruikt 20; 0 zet de begrenzing uit. Verkeer van andere componenten telt niet mee."
    ),
)
