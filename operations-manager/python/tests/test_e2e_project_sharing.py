"""Guard: a sandbox E2E module either shares one project or says why it needs its own.

Creating a project through the wizard costs minutes of real provisioning on the shared
sandbox, so the modules that only read a standard project take ``shared_project`` from
``tests/e2e/conftest.py``. Every module that still creates one declares that with
``pytest.mark.own_project(reason=...)``. The rule for which is which is in
``features/e2e-sandbox-tests.md``.

A plain unit test, so it runs in the default suite and in CI without a cluster.
"""

from __future__ import annotations

import ast
from pathlib import Path

E2E_DIR = Path(__file__).parent / "e2e"
HELPERS_DIR = E2E_DIR / "helpers"

#: The calls that create a project on the cluster. One place, because a creation helper
#: that is missing here makes the guard blind; ``test_every_creating_helper_is_listed``
#: holds that line for new helpers.
CREATION_CALLS = frozenset(
    {
        "create_project_via_wizard",
        "create_project_with_services",
        "walk_create_wizard",
        "walk_create_wizard_with_services",
        "naam_en_sleutel_na_de_wizard",
        "_walk_create_wizard",
    }
)

#: The walkers a new creation helper would be built on.
WIZARD_WALKERS = frozenset({"walk_create_wizard", "walk_create_wizard_with_services"})

DELETION_CALLS = frozenset({"delete_project_via_api", "start_verwijdering"})

SHARED_FIXTURE = "shared_project"
OWN_PROJECT_MARKER = "own_project"


def _called_names(node: ast.AST) -> set[str]:
    """Every function name called below `node`, attribute calls by their last part."""
    names: set[str] = set()
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        if isinstance(child.func, ast.Name):
            names.add(child.func.id)
        elif isinstance(child.func, ast.Attribute):
            names.add(child.func.attr)
    return names


def _pytestmark(tree: ast.Module) -> ast.expr | None:
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "pytestmark" for target in node.targets
        ):
            return node.value
    return None


def _own_project_reason(tree: ast.Module) -> str | None:
    """The reason on ``pytest.mark.own_project`` in ``pytestmark``, or None if absent."""
    marks = _pytestmark(tree)
    if marks is None:
        return None
    for node in ast.walk(marks):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == OWN_PROJECT_MARKER:
            for keyword in node.keywords:
                if keyword.arg == "reason" and isinstance(keyword.value, ast.Constant):
                    return str(keyword.value.value).strip()
            return ""
    return None


def _uses_fixture(tree: ast.Module, fixture: str) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and any(argument.arg == fixture for argument in node.args.args):
            return True
    return False


def module_violations(path: Path) -> list[str]:
    """What is wrong with one E2E module, as sentences; empty when it follows the rule."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    creates = _called_names(tree) & CREATION_CALLS
    reason = _own_project_reason(tree)
    violations: list[str] = []

    if creates and reason is None:
        violations.append(
            f"{path.name} creates a project ({', '.join(sorted(creates))}) without "
            f'pytest.mark.{OWN_PROJECT_MARKER}(reason="..."): share {SHARED_FIXTURE} or say why it cannot'
        )
    elif creates and not reason:
        violations.append(f"{path.name} has pytest.mark.{OWN_PROJECT_MARKER} without a reason")

    if not creates and _uses_fixture(tree, SHARED_FIXTURE):
        deletes = _called_names(tree) & DELETION_CALLS
        if deletes:
            violations.append(
                f"{path.name} takes {SHARED_FIXTURE} and calls {', '.join(sorted(deletes))}: "
                "the shared project outlives this module"
            )
    return violations


def test_every_creating_module_says_why_it_cannot_share() -> None:
    violations = [line for path in sorted(E2E_DIR.glob("test_*.py")) for line in module_violations(path)]
    assert not violations, "\n".join(violations)


def test_every_creating_helper_is_listed() -> None:
    """A new creation helper in helpers/ must be in CREATION_CALLS, or the guard is blind."""
    missing = [
        f"helpers/{path.name}::{node.name} walks the create wizard but is not in CREATION_CALLS"
        for path in sorted(HELPERS_DIR.glob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.FunctionDef)
        and _called_names(node) & WIZARD_WALKERS
        and node.name not in CREATION_CALLS
    ]
    assert not missing, "\n".join(missing)


def test_a_new_module_without_the_marker_is_refused(tmp_path: Path) -> None:
    module = tmp_path / "test_sandbox_nieuw.py"
    module.write_text(
        "import pytest\n"
        "pytestmark = [pytest.mark.e2e, pytest.mark.sandbox]\n"
        "def test_iets(sandbox_url, forgejo, sandbox_context):\n"
        "    create_project_via_wizard(sandbox_context, sandbox_url, forgejo, 'x', user_email='a@b')\n",
        encoding="utf-8",
    )
    assert module_violations(module), "a module that creates a project without the marker must be refused"


def test_a_sharing_module_that_deletes_is_refused(tmp_path: Path) -> None:
    module = tmp_path / "test_sandbox_deelt.py"
    module.write_text(
        "import pytest\n"
        "pytestmark = [pytest.mark.e2e, pytest.mark.sandbox]\n"
        "def test_iets(shared_project, sandbox_url):\n"
        "    delete_project_via_api(sandbox_url, shared_project.name, shared_project.api_key)\n",
        encoding="utf-8",
    )
    assert module_violations(module), "a module that deletes the shared project must be refused"
