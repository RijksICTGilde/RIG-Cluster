"""Ratchet: which API entrances still change a project file outside the engine.

A route that changes a project file hands its input to
:func:`opi.http.project_edit.edit_project_file`, which merges it with the write set of that
entrance's flow and then weighs and saves it through ``update_project``. Nothing outside that
write set is written, so this list is also the answer to "which paths can an entrance still
write without a declared write set".

Measured over every mutating route behind a credential: the project key, the user token or
the portal session. Whether a route is an entrance of the engine is read off its own body,
which is exact; what it does instead stands in the baseline next to it. The list can only
shrink.

The session routes are in because the three portal writes that bypassed the engine
(the env-vars window, the portal deletes of a component and of an attachment) carried none
of the API markers, so this gate did not see them.
"""

from __future__ import annotations

import ast
import json
import sys
from functools import cache
from pathlib import Path
from typing import Any

from opi.http.auth.endpoint_util import REQUIRES_PROJECT_NAME
from opi.http.auth.user_token_auth import REQUIRES_USER_TOKEN
from opi.server import app

BASELINE = Path(__file__).parent / "golden" / "own_writers.json"

MUTATING = frozenset({"POST", "PUT", "PATCH", "DELETE"})

#: Calling one of these is what makes a route an entrance of the engine.
ENGINE_CALLS = frozenset(
    {"edit_project_file", "update_project", "record_approval_decision", "apply_modal_edit", "create_project_file"}
)

#: The route markers that say a route runs on a credential: an API one, or the portal session.
MARKERS = (REQUIRES_PROJECT_NAME, REQUIRES_USER_TOKEN, "_requires_sso")


def _endpoint_calls(func: Any) -> set[str]:
    """The names this endpoint calls, through its own module and the handlers it holds.

    Read off the module's own source rather than ``inspect.getsource`` of the function: that
    one carries the decorators, which do not parse on their own. A route that hands its work
    to a helper next to it reaches the engine just as much as one that calls it itself, so
    the walk follows the functions of that same module.

    The endpoint itself is found by the line its code object starts on, not by its name: a
    generated route (the per-service config routes) is a closure whose ``__name__`` was
    replaced, and a lookup by name finds nothing for it. From there on names are enough.

    A generated route whose work is a function a service DECLARED (the action routes) calls
    it through a field of that declaration, which no static walk can resolve. Those are
    picked up through the closure the route was built with, so such a route is weighed on
    what its handler really does.
    """
    while hasattr(func, "__wrapped__"):
        func = func.__wrapped__
    return _calls_of(func) | {name for held in _held_callables(func) for name in _calls_of(held)}


def _engine_callers_of(module: Any) -> frozenset[str]:
    """The module-level functions of *module* that reach the engine themselves.

    A route that hands its write to an entrance module next to it (``opi/http/member_edit.py``
    for a member or token change) reaches the engine through that call. Resolved on the module
    the name really points at, not on a list of names: an entrance that stops calling the
    engine stops counting here.
    """
    path = getattr(module, "__file__", None)
    if path is None:
        return frozenset()
    _, by_name = _module_functions(path)
    reaching = {name for name, calls in by_name.items() if calls & ENGINE_CALLS}
    while True:
        grown = {name for name, calls in by_name.items() if calls & reaching}
        if grown <= reaching:
            return frozenset(reaching)
        reaching |= grown


def _calls_of(func: Any) -> set[str]:
    """The names *func* calls, the module-level functions it calls walked through.

    A call into another module is followed one step: when the name resolves to a function of
    an entrance module that calls the engine itself, the engine call comes back here.
    """
    while hasattr(func, "__wrapped__"):
        func = func.__wrapped__
    module = sys.modules.get(getattr(func, "__module__", "") or "")
    path = getattr(module, "__file__", None)
    code = getattr(func, "__code__", None)
    if path is None or code is None:
        return set()

    by_line, by_name = _module_functions(path)
    start = by_line.get(code.co_firstlineno)
    if start is None:
        return set()

    seen: set[str] = set()
    calls = set(start)
    todo = [name for name in start if name in by_name]
    while todo:
        current = todo.pop()
        if current in seen:
            continue
        seen.add(current)
        calls |= by_name[current]
        todo.extend(called for called in by_name[current] if called in by_name)

    for name in sorted(calls):
        imported = getattr(module, name, None)
        other = sys.modules.get(getattr(imported, "__module__", "") or "")
        if other is not None and other is not module and name in _engine_callers_of(other):
            calls |= ENGINE_CALLS & {"update_project"}
    return calls


def _held_callables(func: Any) -> list[Any]:
    """The functions this endpoint holds in its closure, one object deep.

    A generated route closes over the declaration it serves, and the function that does the
    work is a field of it.
    """
    held: list[Any] = []
    for cell in getattr(func, "__closure__", None) or ():
        try:
            value = cell.cell_contents
        except ValueError:  # an empty cell, during construction
            continue
        if callable(value) and hasattr(value, "__code__"):
            held.append(value)
            continue
        fields = vars(value).values() if hasattr(value, "__dict__") else ()
        held.extend(field for field in fields if callable(field) and hasattr(field, "__code__"))
    return held


@cache
def _module_functions(path: str) -> tuple[dict[int, frozenset[str]], dict[str, frozenset[str]]]:
    """The names each function in this module calls, by start line and by name.

    By line for every function, nested ones included, to find one exact function. By name
    only for the functions at module level, to follow what that one calls: a generated route
    is a closure and several of them share the name ``endpoint``, so following a name into a
    nested scope would mix up what unrelated routes do.
    """
    tree = _module_tree(path)
    by_line: dict[int, frozenset[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            calls = _called_names(node)
            # A decorated function's code object starts on its first decorator.
            for line in {node.lineno, *(d.lineno for d in node.decorator_list)}:
                by_line[line] = calls
    by_name = {
        node.name: _called_names(node) for node in tree.body if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    return by_line, by_name


def _called_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> frozenset[str]:
    """Every name this function body calls."""
    calls: set[str] = set()
    for inner in ast.walk(node):
        if isinstance(inner, ast.Call):
            callee = inner.func
            calls.add(callee.attr if isinstance(callee, ast.Attribute) else getattr(callee, "id", ""))
    return frozenset(calls)


@cache
def _module_tree(path: str) -> ast.Module:
    return ast.parse(Path(path).read_text(encoding="utf-8"), filename=path)


def credentialed_mutating_routes() -> dict[str, set[str]]:
    """Per ``METHOD path`` the names its body calls, for the mutating credentialed routes."""
    found: dict[str, set[str]] = {}
    for route in app.routes:
        endpoint = getattr(route, "endpoint", None)
        if endpoint is None or not any(getattr(endpoint, marker, False) for marker in MARKERS):
            continue
        methods = MUTATING & set(getattr(route, "methods", None) or ())
        for method in sorted(methods):
            found[f"{method} {route.path}"] = _endpoint_calls(endpoint)
    return found


def own_writers() -> list[str]:
    """The mutating credentialed routes that are not an entrance of the engine."""
    return sorted(key for key, calls in credentialed_mutating_routes().items() if not calls & ENGINE_CALLS)


def _baseline() -> dict[str, str]:
    return json.loads(BASELINE.read_text(encoding="utf-8"))["own_writers"]


def test_no_entrance_outside_the_baseline() -> None:
    new = [route for route in own_writers() if route not in _baseline()]
    assert not new, (
        "deze muterende routes zijn geen ingang van de engine:\n"
        + "\n".join(f"  {route}" for route in new)
        + "\nelke wijziging van een projectbestand hoort via opi/http/project_edit.py te gaan"
    )


def test_no_baseline_entry_outlives_its_route() -> None:
    """A route that became an entrance, or disappeared, leaves the list."""
    still = set(own_writers())
    stale = sorted(route for route in _baseline() if route not in still)
    assert not stale, "verouderde regels in own_writers.json:\n" + "\n".join(f"  {route}" for route in stale)


def test_every_entry_says_what_it_does_instead() -> None:
    missing = sorted(route for route, reason in _baseline().items() if not str(reason).strip())
    assert not missing, "elke regel noemt wat de route nu doet:\n" + "\n".join(missing)
