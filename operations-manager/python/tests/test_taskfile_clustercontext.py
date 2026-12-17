"""Every task that talks to a cluster names that cluster itself.

On 3 December 2026 `task sandbox:update-operations-manager` ran while the current context of
the shared kubeconfig pointed at odcn-rig-production: the apply went to the production API
and only failed because that API happened to be unreachable. Parallel sessions switch that
context, also halfway through a sequence of commands, so no task may depend on it.

These checks read Taskfile.yaml as text, task by task. Whatever falls outside is listed below
as an explicit list with a reason per line, not as a pattern that silently covers more or
less than it says.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
TASKFILE = REPO_ROOT / "Taskfile.yaml"

#: Tools that talk to the kube API, with the flag that hands them their context.
TOOLS = {"kubectl": "--context", "helm": "--kube-context", "skaffold": "--kube-context"}

#: The vars that carry the context flag; test_context_vars_carry_a_context checks that.
KUBECTL_VARS = ("KUBECTL", "SANDBOX_KUBECTL", "TESTCLUSTER_KUBECTL")

#: Tasks that write their own kubeconfig from kind and set KUBECONFIG, with the reason.
OWN_KUBECONFIG = {
    "test-kubernetes": "writes kind get kubeconfig to a mktemp file and sets KUBECONFIG",
    "test-argocd": "writes kind get kubeconfig to a mktemp file and sets KUBECONFIG",
    "_live-opstelling": "writes kind get kubeconfig to a mktemp file and sets KUBECONFIG",
    "netpol:meet": "writes kind get kubeconfig to a mktemp file and sets KUBECONFIG",
}

#: Writing tasks on the selected cluster that need no guard, with the reason.
NO_GUARD = {
    "kube:check-context": "is the guard itself",
    "staging:set-tokens": "its create is --dry-run=client: the secret goes to the secrets repo",
}

#: Scripts with cluster access that a task starts, and the flag that hands them their cluster.
SCRIPTS_WITH_CLUSTER_ACCESS = {
    "scripts/edit-secret.py": "--context",
    "scripts/setup-kind-registry.sh": "--cluster",
    # Talks through KubectlConnector, which takes no context. Task argocd-orphan-sweep
    # therefore checks that the current context is the selected cluster.
    "scripts/argocd_orphan_sweep.py": None,
    # Talks to the OPI pod on production; the prereq in its header is the current context.
    "scripts/renew-sandbox-cert.sh": None,
}

#: Module entry points (python -m) with cluster access, and the flag that hands them their cluster.
MODULES_WITH_CLUSTER_ACCESS: dict[str, str | None] = {
    "tests.e2e.helpers.sweep": "--kube-context",
    # Task netpol:meet writes kind get kubeconfig to a mktemp file and sets KUBECONFIG.
    "tests.netpol.measure": None,
}

#: kubectl called from python or shell, as the source of a script or a module shows it.
_KUBECTL_CALL = r'(?:\[|,\s*)"kubectl"|(?<![\w.$/{-])kubectl\s+[a-z-]'

#: How a python module reaches the cluster: kubectl itself, or the e2e cluster helper.
_CLUSTER_ACCESS = re.compile(rf"{_KUBECTL_CALL}|helpers import cluster|helpers\.cluster")

#: Verbs with which kubectl changes something in the cluster.
WRITE_VERBS = (
    "apply",
    "create",
    "replace",
    "patch",
    "label",
    "annotate",
    "delete",
    "cp",
    "exec",
    "set",
    "rollout restart",
    "scale",
)

#: Fields holding prose or an error message: text, not a command.
TEXT_FIELDS = ("desc", "summary", "msg")

_TASK_NAME = re.compile(r"^  ([A-Za-z0-9_:.-]+):\s*$")
_TEXT_BLOCK = re.compile(rf"^(\s+)-?\s*({'|'.join(TEXT_FIELDS)}):\s*[|>]")
_FLAGS_BEFORE_VERB = re.compile(r"^(?:\s+(?:-n|--namespace)\s+\S+|\s+--all-namespaces)*\s+")


def _tasks() -> dict[str, list[str]]:
    """Per task its command lines: no prose, no error messages, no comments."""
    tasks: dict[str, list[str]] = {}
    current: str | None = None
    block: int | None = None
    for line in TASKFILE.read_text().split("\n"):
        name = _TASK_NAME.match(line)
        if name:
            current = name.group(1)
            tasks[current] = []
            block = None
        text = _TEXT_BLOCK.match(line)
        if text:
            block = len(text.group(1))
            continue
        if block is not None:
            if line.strip() and (len(line) - len(line.lstrip())) <= block:
                block = None
            else:
                continue
        if current is None:
            continue
        bare = line.strip()
        if not bare or bare.startswith(("#", "- #")):
            continue
        if re.match(rf"^-?\s*({'|'.join(TEXT_FIELDS)}):", bare):
            continue
        tasks[current].append(line)
    return tasks


def _invocations(line: str) -> list[str]:
    """Which tool this line calls as a binary (through a var the name is uppercase)."""
    if "command -v" in line:  # a precondition checking that the binary exists
        return []
    return [tool for tool in TOOLS if re.search(rf"(?<![\w.$/{{-]){tool}(?![\w-])", line)]


def _verb(line: str) -> str | None:
    """The kubectl verb right behind {{.KUBECTL}}, past the namespace flags."""
    if "{{.KUBECTL}}" not in line:
        return None
    rest = _FLAGS_BEFORE_VERB.sub(" ", line.split("{{.KUBECTL}}", 1)[1]).strip()
    return " ".join(rest.split()[:2]) if rest else None


def _cluster_tasks() -> dict[str, list[str]]:
    """Tasks with a line calling a tool or using one of the context-carrying vars."""
    return {
        name: lines
        for name, all_lines in _tasks().items()
        if (
            lines := [
                line
                for line in all_lines
                if _invocations(line) or any(f"{{{{.{var}}}}}" in line for var in KUBECTL_VARS)
            ]
        )
    }


def test_context_vars_carry_a_context() -> None:
    """Every definition of the vars the tasks lean on hands kubectl a context."""
    taskfile = yaml.safe_load(TASKFILE.read_text())
    definitions: list[tuple[str, str]] = [
        (name, str(value)) for name, value in taskfile["vars"].items() if name in KUBECTL_VARS
    ]
    for task in taskfile["tasks"].values():
        if isinstance(task, dict) and isinstance(task.get("vars"), dict):
            definitions += [(name, str(value)) for name, value in task["vars"].items() if name in KUBECTL_VARS]
    found = {name for name, _ in definitions}
    assert found == set(KUBECTL_VARS), f"missing vars: {set(KUBECTL_VARS) - found}"
    for name, value in definitions:
        assert "--context " in value, f"var {name} hands over no context: {value}"


def test_every_call_in_a_cluster_task_names_its_context() -> None:
    """No kubectl, helm or skaffold call leans on the current context."""
    failures = []
    for name, lines in _cluster_tasks().items():
        if name in OWN_KUBECONFIG:
            continue
        for line in lines:
            for tool in _invocations(line):
                # kubectl config edits the kubeconfig on disk and talks to no cluster.
                if tool == "kubectl" and "kubectl config " in line:
                    continue
                if TOOLS[tool] not in line:
                    failures.append(f"{name}: {line.strip()}")
    assert not failures, "calls without a context:\n" + "\n".join(failures)


def test_no_task_switches_the_shared_context() -> None:
    """use-context writes the shared kubeconfig, and that is exactly the race."""
    for name, lines in _tasks().items():
        for line in lines:
            assert "config use-context" not in line, f"{name} switches the shared context"


#: Callers of kube:check-context that pass no local CLUSTER_TYPE override, with the reason.
NO_CLUSTER_TYPE_FORWARD = {
    "staging:setup": "never called with a CLUSTER_TYPE override; its precondition ties CLUSTER_TYPE to the loaded selection",
}


def test_every_guard_call_forwards_cluster_type() -> None:
    """A task overridden with its own CLUSTER_TYPE must hand that override to the guard.

    kube:check-context reads {{.CLUSTER_TYPE}} in its own scope: sandbox:setup calls
    install-cnpg-operator with vars: {CLUSTER_TYPE: sandboxed-local}, and without forwarding
    that override the guard falls back to whatever is ambient (the loaded selection, which can
    be odcn-production on a laptop) instead of sandboxed-local.
    """
    failures = []
    for name, lines in _tasks().items():
        if name in NO_CLUSTER_TYPE_FORWARD:
            continue
        for index, line in enumerate(lines):
            if "task: kube:check-context" not in line:
                continue
            following = lines[index + 1] if index + 1 < len(lines) else ""
            if "CLUSTER_TYPE:" not in following:
                failures.append(f"{name}: {following.strip() or '(no vars line)'}")
    assert not failures, "guard calls that do not forward CLUSTER_TYPE:\n" + "\n".join(failures)


def test_every_writing_task_on_the_selected_cluster_calls_the_guard() -> None:
    """A task that can write with CLUSTER_TYPE=odcn-production asks the guard first."""
    taskfile = yaml.safe_load(TASKFILE.read_text())
    failures = []
    for name, lines in _cluster_tasks().items():
        if name in OWN_KUBECONFIG or name in NO_GUARD:
            continue
        own = (taskfile["tasks"][name].get("vars") or {}).get("KUBECTL")
        # An own KUBECTL with a fixed context never points at the selected cluster.
        if own and "{{.KUBE_CONTEXT}}" not in str(own):
            continue
        writes = [line for line in lines if (_verb(line) or "").startswith(WRITE_VERBS)]
        if writes and not any("kube:check-context" in line for line in _tasks()[name]):
            failures.append(f"{name}: {writes[0].strip()}")
    assert not failures, "writes without kube:check-context:\n" + "\n".join(failures)


def _call_lines() -> list[str]:
    """The taskfile lines, with a \\ continuation glued onto the line it belongs to."""
    return TASKFILE.read_text().replace("\\\n", " ").split("\n")


def test_scripts_with_cluster_access_are_handed_their_cluster() -> None:
    """A script that calls kubectl gets its cluster from the task that starts it."""
    lines = _call_lines()
    for script, flag in SCRIPTS_WITH_CLUSTER_ACCESS.items():
        filename = script.split("/")[-1]
        calls = [line for line in lines if filename in line and not line.strip().startswith("#")]
        assert calls, f"{script} is no longer called; take it out of the list"
        if flag is None:
            continue
        for call in calls:
            assert flag in call, f"{script} gets no {flag}: {call.strip()}"


def test_a_script_without_a_context_flag_gets_a_context_check() -> None:
    """The one script that cannot be handed a context has the check that replaces it.

    scripts/argocd_orphan_sweep.py talks through KubectlConnector, which takes no context, so
    task argocd-orphan-sweep is the only task left leaning on the current context. Without
    this check that task silently sweeps (and with DELETE=1 deletes in) whatever cluster the
    shared kubeconfig happens to point at.
    """
    lines = _tasks()["argocd-orphan-sweep"]
    shell = "\n".join(lines)
    assert "kubectl config current-context" in shell, "the task reads the current context nowhere"
    assert '!= "{{.KUBE_CONTEXT}}"' in shell, "the task does not compare it with the cluster it belongs to"
    assert "exit 1" in shell, "a mismatch does not stop the task"


def _module_calls() -> list[tuple[str, str]]:
    """``(module, line)`` for every ``python -m <module>`` the Taskfile starts."""
    pattern = re.compile(r"python -m ([\w.]+)")
    return [(found.group(1), line) for line in _call_lines() for found in pattern.finditer(line)]


def test_modules_with_cluster_access_are_handed_their_cluster() -> None:
    """A module started with ``python -m`` gets its cluster from the task that starts it.

    The scripts check above reads filenames under scripts/, so a module entry point slips past
    it: tests.e2e.helpers.sweep deletes namespaces and Applications.
    """
    for module, flag in MODULES_WITH_CLUSTER_ACCESS.items():
        calls = [line for found, line in _module_calls() if found == module]
        assert calls, f"{module} is no longer started by a task; take it out of the list"
        if flag is None:
            continue
        for call in calls:
            assert flag in call, f"{module} gets no {flag}: {call.strip()}"


def test_the_list_of_modules_with_cluster_access_is_complete() -> None:
    """A new module reaching the cluster shows up instead of silently using the current context."""
    python_root = REPO_ROOT / "operations-manager" / "python"
    for module, line in _module_calls():
        source = python_root / (module.replace(".", "/") + ".py")
        if not source.is_file() or not _CLUSTER_ACCESS.search(source.read_text()):
            continue
        assert module in MODULES_WITH_CLUSTER_ACCESS, (
            f"{module} reaches the cluster and is started by {line.strip()};"
            " add it to MODULES_WITH_CLUSTER_ACCESS with how it gets its cluster"
        )


def test_the_list_of_scripts_with_cluster_access_is_complete() -> None:
    """A new script calling kubectl shows up instead of silently using the current context."""
    text = TASKFILE.read_text()
    call = re.compile(_KUBECTL_CALL)
    scripts = [*sorted(REPO_ROOT.glob("scripts/**/*.py")), *sorted(REPO_ROOT.glob("scripts/**/*.sh"))]
    for path in scripts:
        relative = str(path.relative_to(REPO_ROOT))
        if path.name not in text or not call.search(path.read_text()):
            continue
        assert relative in SCRIPTS_WITH_CLUSTER_ACCESS, (
            f"{relative} calls kubectl and is started by a task;"
            " add it to SCRIPTS_WITH_CLUSTER_ACCESS with how it gets its cluster"
        )
