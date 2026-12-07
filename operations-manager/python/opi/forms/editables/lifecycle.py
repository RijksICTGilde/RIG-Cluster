"""FormState machine and lifecycle hooks for Editable processing.

Wraps the EditableFormProcessor pipeline with a state machine that fires
hooks registered on Editable instances at each lifecycle stage. Based on
the TAD editable system's state machine pattern.

Usage::

    lifecycle = EditableLifecycle()
    await lifecycle.run_hooks(
        FormState.PRE_SAVE,
        editables=all_editables,
        yaml_data=final_data,
        context={"project_name": "my-project"},
    )
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from opi.forms.editables.editable import FormState  # noqa: TC001 - used at runtime for dict key lookup
from opi.forms.editables.tree import walk_editables

if TYPE_CHECKING:
    from collections.abc import Sequence

    from opi.forms.editables.tree import EditableNode

logger = logging.getLogger(__name__)


def collect_hooks(
    editables: Sequence[EditableNode],
    state: FormState,
) -> list[tuple[str, Any]]:
    """Collect all hooks for a given state from editables, recursing into children.

    Returns a list of (yaml_path, hook) tuples sorted by hook.order.
    """
    hooks = [
        (editable.yaml_path, editable.hooks[state])
        for editable in walk_editables(editables)
        if editable.hooks and state in editable.hooks
    ]
    hooks.sort(key=lambda h: getattr(h[1], "order", 0))
    return hooks


async def run_hooks(
    state: FormState,
    editables: Sequence[EditableNode],
    yaml_data: dict[str, Any],
    context: dict[str, Any] | None = None,
) -> None:
    """Run every hook for *state*, in hook order; each one may mutate *yaml_data*."""
    ctx = context or {}
    hooks = collect_hooks(editables, state)
    for yaml_path, hook in hooks:
        try:
            await hook.execute(yaml_data, ctx)
        except Exception:
            logger.exception("Hook failed for %s at state %s", yaml_path, state)
            raise
