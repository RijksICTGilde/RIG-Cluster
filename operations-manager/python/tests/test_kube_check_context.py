"""The guard ``kube:check-context``: what it lets through and what it stops.

``test_taskfile_clustercontext.py`` enforces that every writing task CALLS this guard. This
file runs the guard's own shell with a kubectl stub, so an inverted check (letting an account
through precisely because it has no rights) fails instead of staying green.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml
from tests.programma import echt_programma

REPO_ROOT = Path(__file__).resolve().parents[3]
TASKFILE = REPO_ROOT / "Taskfile.yaml"

CONTEXT = "odcn-rig-production"
NAMESPACE = "rig-prd-operations"
STAGING_GROUP = "rig-staging-admin-group"


@pytest.fixture(autouse=True)
def _tools() -> None:
    echt_programma("bash")


def _guard_shell(*, cluster_type: str, context_checked: str = "") -> str:
    """The guard's shell with its template variables filled in."""
    cmd = yaml.safe_load(TASKFILE.read_text())["tasks"]["kube:check-context"]["cmds"][0]
    return (
        cmd.replace("{{.CONTEXT_CHECKED}}", context_checked)
        .replace("{{.CLUSTER_TYPE}}", cluster_type)
        .replace("{{.KUBECTL}}", f"kubectl --context {CONTEXT}")
        .replace("{{.KUBE_CONTEXT}}", CONTEXT)
        .replace("{{.RIG_NAMESPACE}}", NAMESPACE)
    )


def _kubectl_stub(bin_dir: Path, log: Path, *, can_i: str, groups: str) -> None:
    """A kubectl that writes down its calls and answers the two checks of the guard."""
    (bin_dir / "kubectl").write_text(
        "#!/bin/bash\n"
        'printf "%s\\n" "$*" >> "$KUBECTL_LOG"\n'
        'case "$*" in\n'
        f'  *"auth can-i"*) printf "%s\\n" "{can_i}";;\n'
        f'  *"auth whoami"*) printf "%s\\n" \'{groups}\';;\n'
        "esac\n"
    )
    (bin_dir / "kubectl").chmod(0o755)
    log.write_text("")


def _run(
    shell: str,
    tmp_path: Path,
    *,
    answer: str = "",
    can_i: str = "no",
    groups: str = "",
    **env: str,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "kubectl.log"
    _kubectl_stub(bin_dir, log, can_i=can_i, groups=groups)
    proc = subprocess.run(
        [echt_programma("bash"), "-c", shell],
        input=answer,
        capture_output=True,
        text=True,
        timeout=60,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "KUBECTL_LOG": str(log), **env},
    )
    return proc, [line for line in log.read_text().split("\n") if line]


def test_production_stops_when_the_account_has_no_rights(tmp_path: Path) -> None:
    """An account that may not write in the target namespace is the wrong context."""
    proc, calls = _run(_guard_shell(cluster_type="odcn-production"), tmp_path, can_i="no")
    assert proc.returncode != 0, proc.stdout
    assert NAMESPACE in proc.stdout
    assert CONTEXT in proc.stdout
    assert any("auth can-i" in call for call in calls)


def test_production_stops_when_the_context_is_unreachable(tmp_path: Path) -> None:
    """kubectl prints nothing on a context it cannot reach, and that is not a yes."""
    proc, _ = _run(_guard_shell(cluster_type="odcn-production"), tmp_path, can_i="")
    assert proc.returncode != 0, proc.stdout


def test_production_asks_for_the_word_and_a_wrong_answer_stops(tmp_path: Path) -> None:
    proc, _ = _run(_guard_shell(cluster_type="odcn-production"), tmp_path, can_i="yes", answer="ja\n")
    assert proc.returncode != 0
    assert "Typ 'productie'" in proc.stdout
    assert "Afgebroken" in proc.stdout


def test_production_passes_on_the_word(tmp_path: Path) -> None:
    proc, _ = _run(_guard_shell(cluster_type="odcn-production"), tmp_path, can_i="yes", answer="productie\n")
    assert proc.returncode == 0, proc.stdout


def test_production_confirm_skips_the_question(tmp_path: Path) -> None:
    """Running unattended: the env var answers, the rights check still runs."""
    proc, calls = _run(
        _guard_shell(cluster_type="odcn-production"), tmp_path, can_i="yes", PRODUCTION_CONFIRM="productie"
    )
    assert proc.returncode == 0, proc.stdout
    assert "Typ 'productie'" not in proc.stdout
    assert any("auth can-i" in call for call in calls)


def test_production_confirm_with_another_word_still_asks(tmp_path: Path) -> None:
    proc, _ = _run(
        _guard_shell(cluster_type="odcn-production"),
        tmp_path,
        can_i="yes",
        answer="nee\n",
        PRODUCTION_CONFIRM="staging",
    )
    assert proc.returncode != 0
    assert "Typ 'productie'" in proc.stdout


def test_staging_stops_without_the_admin_group(tmp_path: Path) -> None:
    proc, calls = _run(
        _guard_shell(cluster_type="odcn-staging"), tmp_path, groups='["system:authenticated"]', answer="staging\n"
    )
    assert proc.returncode != 0, proc.stdout
    assert STAGING_GROUP in proc.stdout
    assert any("auth whoami" in call for call in calls)


def test_staging_passes_with_the_group_and_the_word(tmp_path: Path) -> None:
    proc, _ = _run(
        _guard_shell(cluster_type="odcn-staging"),
        tmp_path,
        groups=f'["system:authenticated","{STAGING_GROUP}"]',
        STAGING_CONFIRM="staging",
    )
    assert proc.returncode == 0, proc.stdout
    assert "Typ 'staging'" not in proc.stdout


def test_staging_does_not_accept_the_production_word(tmp_path: Path) -> None:
    """Each cluster has its own word; the other one must not open this door."""
    proc, _ = _run(
        _guard_shell(cluster_type="odcn-staging"),
        tmp_path,
        groups=f'["{STAGING_GROUP}"]',
        answer="productie\n",
        STAGING_CONFIRM="productie",
    )
    assert proc.returncode != 0, proc.stdout


@pytest.mark.parametrize("cluster_type", ["sandboxed-local", ""])
def test_a_local_cluster_passes_without_touching_kubectl(cluster_type: str, tmp_path: Path) -> None:
    proc, calls = _run(_guard_shell(cluster_type=cluster_type), tmp_path)
    assert proc.returncode == 0, proc.stdout
    assert calls == []


def test_context_checked_skips_the_whole_guard(tmp_path: Path) -> None:
    """One question per run: the caller that already asked hands this on."""
    proc, calls = _run(_guard_shell(cluster_type="odcn-production", context_checked="true"), tmp_path)
    assert proc.returncode == 0, proc.stdout
    assert calls == []


def test_context_checked_from_the_environment_does_not_skip_the_guard(tmp_path: Path) -> None:
    """Task reads an env var as a variable too, so an export must not disarm the guard."""
    proc, calls = _run(
        _guard_shell(cluster_type="odcn-production", context_checked="true"),
        tmp_path,
        can_i="no",
        CONTEXT_CHECKED="true",
    )
    assert proc.returncode != 0, proc.stdout
    assert any("auth can-i" in call for call in calls)


def test_every_call_the_guard_makes_names_its_context(tmp_path: Path) -> None:
    for cluster_type, groups in [("odcn-production", ""), ("odcn-staging", f'["{STAGING_GROUP}"]')]:
        _, calls = _run(
            _guard_shell(cluster_type=cluster_type),
            tmp_path,
            can_i="no",
            groups=groups,
            answer="nee\n",
        )
        assert calls, f"{cluster_type}: the guard checked nothing"
        for call in calls:
            assert f"--context {CONTEXT}" in call, f"{cluster_type}: {call}"
