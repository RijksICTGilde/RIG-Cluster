"""Reading the named lists of a project file."""

from __future__ import annotations

from typing import Any


def entries_by_name(items: Any) -> dict[str, dict[str, Any]]:  # noqa: ANN401  # a project-file value
    """The named entries of a project list, keyed by name. An unnamed entry is skipped."""
    return {str(item["name"]): item for item in items or [] if isinstance(item, dict) and item.get("name")}
