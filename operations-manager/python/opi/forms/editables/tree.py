"""One walk over a tree of editables, whether an entrance holds visualizers or not.

The data steps of a change (which paths may be written, which hooks run, which fields are
transient) read nothing but the ``Editable``. A UI entrance holds its editables inside
``EditableVisualizer`` objects, an API entrance holds them bare, and both hand the same tree
to the same step through :func:`walk_editables`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from opi.forms.visualizers.visualizer import EditableVisualizer

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from opi.forms.editables.editable import Editable

#: A tree node an entrance may hand in: the editable itself, or its UI binding.
type EditableNode = Editable | EditableVisualizer


def editable_of(node: EditableNode) -> Editable:
    """The editable a node carries."""
    return node.editable if isinstance(node, EditableVisualizer) else node


def walk_editables(nodes: Sequence[EditableNode]) -> Iterator[Editable]:
    """Every editable in *nodes*, parent before its children, depth first.

    A UI binding can carry children its editable does not (a group whose fields hang off the
    visualizer), so both sets are walked. Each editable is yielded once, so a hook on an
    editable that is reachable twice still runs once.
    """
    yield from _walk(nodes, set())


def _walk(nodes: Sequence[EditableNode], seen: set[int]) -> Iterator[Editable]:
    for node in nodes:
        editable = editable_of(node)
        if id(editable) in seen:
            continue
        seen.add(id(editable))
        yield editable
        children: list[EditableNode] = list(getattr(node, "children", None) or [])
        children.extend(editable.children or [])
        yield from _walk(children, seen)
