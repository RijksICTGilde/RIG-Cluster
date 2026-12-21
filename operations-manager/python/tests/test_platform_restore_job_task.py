"""The Taskfile wrapper around the restore Job: `platform-backup:restore` and `restore-drop`.

`tests/test_platform_restore_job.py` measures the script inside the manifest; this measures
the shell in `_platform-restore-job` that fills DB, SNAPSHOT and MODE into that manifest with
`yq`, pins the sandbox UID, polls the Job, and turns a failed Job into a non-zero exit. A test
on the YAML text would not see a substitution landing in the wrong field or a poll that never
breaks.
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from tests.programma import echt_programma

REPO_ROOT = Path(__file__).resolve().parents[3]
TASKFILE = REPO_ROOT / "Taskfile.yaml"
MANIFEST = REPO_ROOT / "infrastructure/bootstrap/infrastructure/postgresql/database/restore/platform-restore-job.yaml"
TASK_NAME = "_platform-restore-job"


@pytest.fixture(scope="module")
def taskfile() -> dict:
    return yaml.safe_load(TASKFILE.read_text())


@pytest.fixture(scope="module")
def task_shell(taskfile: dict) -> str:
    return next(cmd for cmd in taskfile["tasks"][TASK_NAME]["cmds"] if isinstance(cmd, str))


def _render(shell: str, *, db: str, snapshot: str, mode: str, cluster_type: str, timeout: str = "900") -> str:
    return (
        shell.replace("{{.KUBECTL}}", "kubectl")
        .replace("{{.RIG_NAMESPACE}}", "rig-system")
        .replace("{{.JOB}}", "rig-db-platform-restore")
        .replace("{{.MANIFEST}}", str(MANIFEST))
        .replace("{{.TIMEOUT}}", timeout)
        .replace("{{.CLUSTER_TYPE}}", cluster_type)
        .replace("{{shellQuote .DB}}", shlex.quote(db))
        .replace("{{shellQuote .SNAPSHOT}}", shlex.quote(snapshot))
        .replace("{{shellQuote .MODE}}", shlex.quote(mode))
    )


def _stub_bin(tmp_path: Path, *, outcome: str) -> Path:
    """Stubs for kubectl: records `apply`'s stdin, and answers `get job` with the given outcome."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    condition = {"succeeded": "True ", "failed": " True", "unknown": "Unknown Unknown"}[outcome]
    (bin_dir / "kubectl").write_text(
        "#!/bin/bash\n"
        'case "$*" in\n'
        '  *"apply -f -") cat > "$WORK/applied.yaml" ;;\n'
        f"  *\"get job\"*) echo '{condition}' ;;\n"
        '  *"logs job/"*) echo "log of job/rig-db-platform-restore" ;;\n'
        "  *) ;;\n"
        "esac\n"
        'printf "%s\\n" "$*" >> "$WORK/kubectl.log"\n'
        "exit 0\n"
    )
    (bin_dir / "yq").symlink_to(echt_programma("yq"))
    for stub in bin_dir.iterdir():
        if not stub.is_symlink():
            stub.chmod(0o755)
    return bin_dir


def _run(shell: str, tmp_path: Path, bin_dir: Path) -> tuple[int, str]:
    bash = echt_programma("bash")
    proc = subprocess.run(
        [bash, "-c", shell],
        cwd=tmp_path,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path), "WORK": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    return proc.returncode, proc.stdout + proc.stderr


@pytest.fixture(autouse=True)
def _tooling() -> None:
    for program in ("bash", "yq"):
        if shutil.which(program) is None:
            pytest.skip(f"{program} is missing")


def test_db_snapshot_and_mode_land_in_the_applied_manifest(task_shell: str, tmp_path: Path) -> None:
    bin_dir = _stub_bin(tmp_path, outcome="succeeded")
    shell = _render(task_shell, db="keycloak", snapshot="k9", mode="restore", cluster_type="odcn-production")

    code, output = _run(shell, tmp_path, bin_dir)

    assert code == 0, output
    applied = yaml.safe_load((tmp_path / "applied.yaml").read_text())
    environment = {
        e["name"]: e["value"] for e in applied["spec"]["template"]["spec"]["containers"][0]["env"] if "value" in e
    }
    assert environment["DB"] == "keycloak"
    assert environment["SNAPSHOT"] == "k9"
    assert environment["MODE"] == "restore"


def test_the_sandbox_pins_a_numeric_uid(task_shell: str, tmp_path: Path) -> None:
    """The image's USER is a name; without this the kubelet refuses the pod under runAsNonRoot."""
    bin_dir = _stub_bin(tmp_path, outcome="succeeded")
    shell = _render(task_shell, db="keycloak", snapshot="", mode="restore", cluster_type="sandboxed-local")

    code, output = _run(shell, tmp_path, bin_dir)

    assert code == 0, output
    applied = yaml.safe_load((tmp_path / "applied.yaml").read_text())
    assert applied["spec"]["template"]["spec"]["securityContext"]["runAsUser"] == 1001


def test_odcn_does_not_get_the_sandbox_uid(task_shell: str, tmp_path: Path) -> None:
    bin_dir = _stub_bin(tmp_path, outcome="succeeded")
    shell = _render(task_shell, db="keycloak", snapshot="", mode="restore", cluster_type="odcn-production")

    code, output = _run(shell, tmp_path, bin_dir)

    assert code == 0, output
    applied = yaml.safe_load((tmp_path / "applied.yaml").read_text())
    assert "runAsUser" not in applied["spec"]["template"]["spec"]["securityContext"]


def test_a_successful_job_exits_zero_and_prints_its_log(task_shell: str, tmp_path: Path) -> None:
    bin_dir = _stub_bin(tmp_path, outcome="succeeded")
    shell = _render(task_shell, db="keycloak", snapshot="", mode="restore", cluster_type="odcn-production")

    code, output = _run(shell, tmp_path, bin_dir)

    assert code == 0, output
    assert "log of job/rig-db-platform-restore" in output
    assert _deletes(tmp_path) == 2, "the finished job was not cleaned up"


def test_a_failed_job_exits_non_zero(task_shell: str, tmp_path: Path) -> None:
    """A failed restore has to fail the task, or a script calling it would read success."""
    bin_dir = _stub_bin(tmp_path, outcome="failed")
    shell = _render(task_shell, db="keycloak", snapshot="", mode="restore", cluster_type="odcn-production")

    code, output = _run(shell, tmp_path, bin_dir)

    assert code == 1, output
    assert "failed" in output


def test_a_job_that_never_completes_times_out_non_zero(task_shell: str, tmp_path: Path) -> None:
    """Neither Complete nor Failed before the deadline is also a failure, not a silent 0.

    The job stays: a TIMEOUT under activeDeadlineSeconds would otherwise delete a restore
    that is still writing into <db>_restore.
    """
    bin_dir = _stub_bin(tmp_path, outcome="unknown")
    shell = _render(task_shell, db="keycloak", snapshot="", mode="restore", cluster_type="odcn-production", timeout="1")

    code, output = _run(shell, tmp_path, bin_dir)

    assert code == 1, output
    assert "niet klaar" in output
    assert _deletes(tmp_path) == 1, "a job that may still be running was deleted"


def _deletes(tmp_path: Path) -> int:
    """How often the shell asked kubectl to delete the job; the first one precedes the apply."""
    calls = (tmp_path / "kubectl.log").read_text().splitlines()
    return sum(1 for call in calls if call.startswith("-n rig-system delete job rig-db-platform-restore"))


@pytest.mark.parametrize("value", ['keycloak"; touch pwned; "', "keycloak$(touch pwned)"])
def test_a_quote_or_a_dollar_in_db_stays_a_value(task_shell: str, tmp_path: Path, value: str) -> None:
    """DB reaches the shell and yq quoted, so it can never run or close the expression."""
    bin_dir = _stub_bin(tmp_path, outcome="succeeded")
    shell = _render(task_shell, db=value, snapshot="", mode="restore", cluster_type="odcn-production")

    code, output = _run(shell, tmp_path, bin_dir)

    assert code == 0, output
    assert not (tmp_path / "pwned").exists(), "DB was executed instead of passed on"
    applied = yaml.safe_load((tmp_path / "applied.yaml").read_text())
    environment = {
        e["name"]: e["value"] for e in applied["spec"]["template"]["spec"]["containers"][0]["env"] if "value" in e
    }
    assert environment["DB"] == value


def test_the_default_timeout_is_not_shorter_than_the_jobs_own_deadline(taskfile: dict) -> None:
    """A TIMEOUT below activeDeadlineSeconds ends the wait while the Job can still be running."""
    default_timeout = int(taskfile["tasks"][TASK_NAME]["vars"]["TIMEOUT"].replace('{{default "', "").split('"')[0])
    manifest = yaml.safe_load(MANIFEST.read_text())
    active_deadline_seconds = manifest["spec"]["activeDeadlineSeconds"]

    assert default_timeout >= active_deadline_seconds
