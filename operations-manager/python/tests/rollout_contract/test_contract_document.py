"""The contract document and the tests that pin its deviations stay in step.

``docs/development/wanneer-een-wijziging-live-is.md`` lists the places where the code
deviates from the contract, as headings ``### D<n>.``. Every one of them needs at least one
test carrying ``@pytest.mark.contract_deviation("D<n>")``, and every such marker needs its
heading. Without this, a phase that solves a deviation can leave the heading standing, or a
test can keep pinning something the document no longer claims.

The markers are read with ``ast``, not by collecting the suite: a collection would load every
test module, and this guard has to hold even while one of them is broken.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]
DOCUMENT = TESTS.parents[2] / "docs" / "development" / "wanneer-een-wijziging-live-is.md"

_HEADING = re.compile(r"^### (D\d+)\.", re.MULTILINE)


def documented_deviations() -> set[str]:
    return set(_HEADING.findall(DOCUMENT.read_text(encoding="utf-8")))


def pinned_deviations() -> dict[str, set[str]]:
    """Deviation id -> the test files that pin it."""
    pinned: dict[str, set[str]] = {}
    for path in sorted(TESTS.rglob("test_*.py")):
        source = path.read_text(encoding="utf-8")
        # Parsing every test file costs seconds; only a file naming the marker can carry one.
        if "contract_deviation" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for decorator in node.decorator_list:
                if not (isinstance(decorator, ast.Call) and decorator.args):
                    continue
                target = decorator.func
                if not (isinstance(target, ast.Attribute) and target.attr == "contract_deviation"):
                    continue
                first = decorator.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    pinned.setdefault(first.value, set()).add(path.name)
    return pinned


def test_the_document_is_where_the_tests_say_it_is() -> None:
    assert DOCUMENT.is_file(), DOCUMENT


def test_every_deviation_in_the_document_has_a_pinning_test() -> None:
    pinned = pinned_deviations()
    without = sorted(documented_deviations() - set(pinned))

    assert not without, f"no pinning test for {', '.join(without)}"


def test_every_pinning_test_names_a_deviation_in_the_document() -> None:
    documented = documented_deviations()
    unknown = {
        deviation: sorted(files) for deviation, files in pinned_deviations().items() if deviation not in documented
    }

    assert not unknown, f"marker without a heading in the document: {unknown}"
