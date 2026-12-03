"""Visualizers for the vault service: the per-deployment key list."""

from __future__ import annotations

from opi.forms.editables.editable import WidgetType
from opi.forms.visualizers.visualizer import EditableVisualizer
from opi.services.catalog.vault.editables import VAULT_KEY_ITEM_EDITABLE, VAULT_KEYS_EDITABLE

VAULT_KEY_ITEM = EditableVisualizer(
    editable=VAULT_KEY_ITEM_EDITABLE,
    widget=WidgetType.TEXT,
    label="Sleutelnaam",
    help_text=(
        "De naam zoals die in de vault staat. De waarde komt als bestand in de pod te staan, "
        "onder dezelfde naam. Staat de sleutel nog niet in de vault, dan meldt de pod dat bij "
        "het starten."
    ),
)

VAULT_KEYS = EditableVisualizer(
    editable=VAULT_KEYS_EDITABLE,
    widget=WidgetType.SEQUENCE,
    children=[VAULT_KEY_ITEM],
    label="Sleutels uit de vault",
    description=(
        "Deze sleutels leest elk component van deze deployment als bestand. Je zet de waarden "
        "zelf in de vault; ZAD regelt alleen wie erbij mag."
    ),
)

#: Only the sequence: the item sits inside it as a child, the way the renderer expects.
#: Listed separately it would be a field of the section that no layout draws, and such a
#: field submits empty on every save.
VAULT_DEPLOYMENT_VISUALIZERS = [VAULT_KEYS]
