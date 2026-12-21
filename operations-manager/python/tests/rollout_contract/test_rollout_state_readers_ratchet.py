"""A ratchet on who reads ArgoCD's state themselves, and who starts a rollout themselves.

A ratchet is a gate with a baseline that can only shrink (chapter 11 of
``docs/development/coding-rules.md``): what existed when it went on stays in the list, new
code falls under it at once, and a cleanup round can only make the list shorter.

The contract is in ``docs/development/wanneer-een-wijziging-live-is.md``. It wants one place
that answers "is this rollout done, failed, still busy or superseded" (R1 to R4) and one
entrance that starts a rollout (R6). Every file counted here answers one of those questions
on its own. Each phase of the contract lowers these numbers; nothing may raise them.

Counted with ``ast`` and not with a grep: a grep also counts the key in a docstring or a
comment, and then the gate guards something other than it says.
"""

from __future__ import annotations

import ast
from functools import cache
from pathlib import Path

OPI = Path(__file__).resolve().parents[1].parent / "opi"
DOCUMENT = "docs/development/wanneer-een-wijziging-live-is.md"

#: Fields of an Application or a Deployment that say what ArgoCD or Kubernetes actually did.
#: Reading one is answering R1 or R4 yourself.
STATE_KEYS = frozenset({"operationState", "reconciledAt", "syncResult", "observedGeneration", "readyReplicas"})

#: Calls that fetch an Application to judge it by.
READER_CALLS = frozenset(
    {"get_application_status", "list_applications", "get_argocd_application", "list_argocd_applications"}
)

#: Calls that set a rollout going, or wait for one.
STARTER_CALLS = frozenset(
    {"process_project_from_git", "trigger_reprocessing", "wait_for_application_synced", "refresh_application"}
)

#: Measured on 66c9abb7b. Per file: how many state reads and how many rollout starts.
BASELINE: dict[str, dict[str, int]] = {
    "opi/api/resource_router.py": {"starters": 1},
    "opi/api/router.py": {"starters": 1},
    "opi/api/v2/router.py": {"readers": 1},
    "opi/connectors/argo.py": {"readers": 2, "starters": 2},
    "opi/connectors/kubectl.py": {"readers": 4},
    "opi/jobs/reconciliation.py": {"starters": 1},
    "opi/manager/argo_manager.py": {"readers": 8, "starters": 1},
    "opi/manager/delete_project_manager.py": {"readers": 2, "starters": 3},
    "opi/manager/project/argocd_sync.py": {"readers": 3, "starters": 3},
    "opi/manager/project/deployment_removal.py": {"starters": 1},
    "opi/manager/project/infrastructure.py": {"starters": 1},
    "opi/manager/project/rollout.py": {"readers": 1, "starters": 2},
    "opi/manager/project_manager.py": {"starters": 2},
    "opi/manager/service/rollout.py": {"starters": 1},
    "opi/runtime/backup/backup_tasks.py": {"starters": 1},
    "opi/runtime/periodic/failed_sync_reconciler.py": {"readers": 1},
    "opi/runtime/tasks/simple_background.py": {"readers": 1},
    "opi/runtime/tasks/task_handlers_components.py": {"starters": 5},
    "opi/runtime/tasks/task_handlers_operations.py": {"starters": 2},
    "opi/runtime/tasks/task_handlers_project.py": {"starters": 1},
    "opi/services/argocd_operation.py": {"readers": 3},
    "opi/services/argocd_overview.py": {"readers": 3},
    "opi/services/catalog/attachments/task.py": {"starters": 2},
    "opi/services/catalog/deployment_shutdown/flow.py": {"starters": 1},
    "opi/services/catalog/sleep_mode/flow.py": {"starters": 3},
    "opi/services/catalog/sleep_mode/scheduler.py": {"starters": 1},
    "opi/services/deployment_diagnostics.py": {"readers": 4},
    "opi/services/oom_watcher.py": {"readers": 1},
    "opi/services/resource_tuning_service.py": {"starters": 2},
    "opi/web/router.py": {"readers": 4},
}


def _string(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _called_name(call: ast.Call) -> str | None:
    target = call.func
    if isinstance(target, ast.Attribute):
        return target.attr
    if isinstance(target, ast.Name):
        return target.id
    return None


def _count(tree: ast.AST) -> dict[str, int]:
    readers = starters = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and _string(node.slice) in STATE_KEYS:
            readers += 1
            continue
        if not isinstance(node, ast.Call):
            continue
        name = _called_name(node)
        if (name == "get" and node.args and _string(node.args[0]) in STATE_KEYS) or name in READER_CALLS:
            readers += 1
        elif name in STARTER_CALLS:
            starters += 1
    return {kind: value for kind, value in (("readers", readers), ("starters", starters)) if value}


#: Only a file whose source names one of these can count, so the rest is never parsed.
_NAMES = frozenset(STATE_KEYS | READER_CALLS | STARTER_CALLS)


@cache
def measure() -> dict[str, dict[str, int]]:
    """Per file under ``opi/`` the state reads and rollout starts it does itself."""
    counts: dict[str, dict[str, int]] = {}
    for path in sorted(OPI.rglob("*.py")):
        if "migrations" in path.parts:
            continue
        source = path.read_text(encoding="utf-8")
        if not any(name in source for name in _NAMES):
            continue
        found = _count(ast.parse(source))
        if found:
            counts[str(path.relative_to(OPI.parent))] = found
    return counts


def test_no_new_place_reads_the_rollout_state_or_starts_a_rollout() -> None:
    measured = measure()
    grown = {
        name: (BASELINE.get(name, {}), counts) for name, counts in measured.items() if counts != BASELINE.get(name, {})
    }
    higher = {
        name: (was, now)
        for name, (was, now) in grown.items()
        if any(now.get(kind, 0) > was.get(kind, 0) for kind in ("readers", "starters"))
    }

    assert not higher, f"new or extra answers to the rollout contract ({DOCUMENT}): " + "; ".join(
        f"{name}: baseline {was}, now {now}" for name, (was, now) in sorted(higher.items())
    )


def test_the_baseline_holds_no_place_that_is_already_cleaned_up() -> None:
    """A phase that solves a deviation takes its rows out of the baseline in the same change."""
    measured = measure()
    stale = {
        name: (counts, measured.get(name, {}))
        for name, counts in BASELINE.items()
        if any(counts.get(kind, 0) > measured.get(name, {}).get(kind, 0) for kind in ("readers", "starters"))
    }

    assert not stale, f"the baseline is behind the code ({DOCUMENT}); lower these rows in this change: " + "; ".join(
        f"{name}: baseline {was}, now {now}" for name, (was, now) in sorted(stale.items())
    )
