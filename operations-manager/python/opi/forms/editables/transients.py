"""Dropping the fields that take part in a change but must not be saved.

A transient field (a staged upload, a request for a subdomain) is read by validators and
PRE_SAVE hooks and then has to disappear, whichever entrance submitted it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from opi.forms.editables.path import resolve_path
from opi.forms.editables.service_path import smart_get_value
from opi.forms.editables.tree import walk_editables

if TYPE_CHECKING:
    from collections.abc import Sequence

    from opi.forms.editables.editable import Editable
    from opi.forms.editables.tree import EditableNode


def concrete_paths(editable: Editable, data: dict[str, Any]) -> list[str]:
    """Where this editable's value actually sits in *data*.

    A wildcard path (``components[*]/name``) is one path per item in the list it points
    into; every other path is itself.
    """
    path = editable.yaml_path
    if "[*]" not in path:
        return [path]
    items = smart_get_value(data, path.split("[*]")[0])
    if not isinstance(items, list):
        return []
    return [resolve_path(path, index) for index in range(len(items))]


def strip_transients(data: dict[str, Any], editables: Sequence[EditableNode]) -> None:
    """Remove every transient field of *editables* from *data*, in place."""
    for editable in walk_editables(editables):
        if not editable.transient:
            continue
        for path in concrete_paths(editable, data):
            _delete_leaf(data, path)


def _delete_leaf(data: dict[str, Any], path: str) -> None:
    """Delete a leaf key from nested data by its path."""
    parts = path.split("/")
    if len(parts) == 1:
        data.pop(parts[0], None)
        return
    parent = smart_get_value(data, "/".join(parts[:-1]))
    if isinstance(parent, dict):
        parent.pop(parts[-1], None)
