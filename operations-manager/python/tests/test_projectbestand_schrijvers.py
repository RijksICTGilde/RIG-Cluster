"""Ratchet: who may write a whole project file.

Every change a user or an API client makes goes through ``opi/manager/project/update.py``,
so one place weighs the change, saves it and names the rollout. What is left over are the
system writers: the tuner, the observation, a migration, a restore. They are named in the
baseline below with the reason they are not an edit.

The list can only shrink. A new writer makes this test red, and a file that stops writing has
to leave the baseline, so an entry cannot outlive the write it was written for.

Shrink the baseline with::

    UPDATE_BASELINE=1 uv run pytest tests/test_projectbestand_schrijvers.py -q
"""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path

OPI = Path(__file__).resolve().parents[1] / "opi"
BASELINE = Path(__file__).parent / "golden" / "project_writers.json"

#: The methods that write a whole project file, whichever object they are called on.
WRITERS = frozenset(
    {
        "save_and_commit_project",
        "mutate_and_commit_project",
    }
)

#: The store's own writers. Only counted on a receiver that names the store, because
#: ``save``, ``create`` and ``mutate`` are common method names.
STORE_WRITERS = frozenset({"save", "create", "mutate"})


def _receiver_names_the_store(node: ast.expr) -> bool:
    """Whether this call's receiver is the project store."""
    if isinstance(node, ast.Call):
        return _receiver_names_the_store(node.func)
    if isinstance(node, ast.Attribute):
        return node.attr.endswith("store") or node.attr.endswith("_store")
    if isinstance(node, ast.Name):
        return node.id == "store" or node.id.endswith("_store")
    return False


def _writes_in(path: Path) -> int:
    """How many project-file writes this module performs."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        attr = node.func.attr
        if attr in WRITERS or (attr in STORE_WRITERS and _receiver_names_the_store(node.func.value)):
            found += 1
    return found


def measure() -> dict[str, int]:
    """Per module under ``opi/`` the number of project-file writes, modules without left out."""
    found: dict[str, int] = {}
    for path in sorted(OPI.rglob("*.py")):
        if "migrations" in path.parts:
            continue
        count = _writes_in(path)
        if count:
            found[path.relative_to(OPI.parent).as_posix()] = count
    return found


def load_baseline() -> dict[str, dict[str, object]]:
    return json.loads(BASELINE.read_text(encoding="utf-8"))["writers"]


def test_no_writer_outside_the_baseline() -> None:
    baseline = load_baseline()
    measured = measure()

    if os.environ.get("UPDATE_BASELINE"):
        _shrink(baseline, measured)

    new = {path: count for path, count in measured.items() if path not in baseline}
    assert not new, (
        "deze modules schrijven een projectbestand buiten update.py om:\n"
        + "\n".join(f"  {path} ({count}x)" for path, count in sorted(new.items()))
        + "\nelke gebruikerswijziging hoort via opi/manager/project/update.py te gaan"
    )

    grown = {
        path: (count, int(str(baseline[path]["writes"])))
        for path, count in measured.items()
        if path in baseline and count > int(str(baseline[path]["writes"]))
    }
    assert not grown, "deze modules schrijven meer dan de basislijn toestaat:\n" + "\n".join(
        f"  {path}: {now} nu, {was} toegestaan" for path, (now, was) in sorted(grown.items())
    )


def test_no_baseline_entry_outlives_its_writes() -> None:
    """A module that stopped writing leaves the list, so the baseline cannot only grow."""
    measured = measure()
    stale = sorted(path for path, entry in load_baseline().items() if measured.get(path, 0) < int(str(entry["writes"])))
    assert not stale, (
        "verouderde regels in project_writers.json, draai `UPDATE_BASELINE=1 pytest "
        "tests/test_projectbestand_schrijvers.py`:\n" + "\n".join(f"  {path}" for path in stale)
    )


def test_every_entry_says_why_it_is_not_an_edit() -> None:
    missing = sorted(path for path, entry in load_baseline().items() if not str(entry.get("reason", "")).strip())
    assert not missing, "elke regel in de basislijn heeft een reden nodig (comply or explain):\n" + "\n".join(missing)


def _shrink(baseline: dict[str, dict[str, object]], measured: dict[str, int]) -> None:
    """Write the baseline back with every count lowered to what the code does now."""
    kept = {
        path: {**entry, "writes": measured[path]}
        for path, entry in baseline.items()
        if measured.get(path, 0) > 0 and measured[path] <= int(str(entry["writes"]))
    }
    BASELINE.write_text(json.dumps({"writers": kept}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
