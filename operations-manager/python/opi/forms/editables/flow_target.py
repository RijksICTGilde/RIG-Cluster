"""Where a change writes, when it writes one list item or part of a list.

Both say nothing about rendering: they name a position in the project file, which is what
the engine needs and what an API entrance names just as much as a modal does.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FlowTarget:
    """The one list item a flow writes to.

    The index is known the moment the flow is built, which is what makes the flow's sections
    point at ``components[3]`` rather than ``components[*]``. Declared here it stays a number,
    instead of being pushed into the ``flow_id`` string and parsed back out of that text.
    """

    list_key: str
    """Top-level list this flow writes into, e.g. ``components``."""

    index: int
    """Position in that list."""

    is_new: bool = False
    """True when the item does not exist yet and the flow appends it."""


@dataclass(frozen=True)
class ListSelectable:
    """A list in a flow of which the modal may show only part.

    A list modal normally renders every item. With a selection it renders only the
    named ones, and the save splices them back into the stored list, so everything
    outside the selection is neither shown nor submitted and cannot be touched.
    """

    list_path: str
    """Where the list sits, e.g. ``components`` or ``deployments[2]/components``."""

    key_field: str
    """The field that names an item: ``name`` for a component, ``reference`` for its
    use in a deployment."""


#: The project's component list, the one list two flows narrow to a selection.
COMPONENTS_SELECTABLE = ListSelectable("components", "name")
