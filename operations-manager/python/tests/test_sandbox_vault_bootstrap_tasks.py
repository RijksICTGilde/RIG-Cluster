"""Tests for the sandbox Taskfile repairs made while measuring the vault on the shared cluster.

`sandbox:sync`: two bugs were fixed together - a hardcoded local port (3000) that silently
collided with whatever else already listens there, and a cleanup that killed the
port-forward right after the clone, before the later `git push` that still needs it. This
runs the actual shell fragment from the Taskfile against a fake `kubectl` and `git` on
PATH, so a regression on either point makes the push fail for real, not just change text.

`sandbox:generate-env-secrets`: a `fixed: no` field must get a real random value rather
than the sandbox's fixed password. The vault has no slot here any more: OPI logs in with
its own service account (RC-542), so a leftover `OPENBAO_TOKEN` anywhere is a value
somebody would still fill in and nothing would read.
"""

import os
import re
import stat
import subprocess
import time
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
TASKFILE = REPO_ROOT / "Taskfile.yaml"

FAKE_KUBECTL = """#!/bin/sh
case "$1" in
  wait)
    exit 0
    ;;
  port-forward)
    echo "Forwarding from 127.0.0.1:$FAKE_PF_PORT -> 3000"
    touch "$FAKE_PF_MARKER"
    trap 'rm -f "$FAKE_PF_MARKER"; exit 0' TERM
    while true; do sleep 0.1; done
    ;;
  annotate)
    exit 0
    ;;
  *)
    exit 0
    ;;
esac
"""

FAKE_GIT = """#!/bin/sh
while [ "$1" = "-c" ]; do shift 2; done
cmd="$1"
shift
case "$cmd" in
  clone)
    url="$1"
    dest="$2"
    case "$url" in
      *localhost*)
        echo "fake-git: cloning from $url" >&2
        mkdir -p "$dest/.git"
        exit 0
        ;;
      *)
        exit 1
        ;;
    esac
    ;;
  push)
    if [ ! -f "$FAKE_PF_MARKER" ]; then
      echo "fake-git: push reached after the port-forward was already killed" >&2
      exit 1
    fi
    echo "$1 $2" >> "$FAKE_GIT_LOG"
    exit 0
    ;;
  diff)
    exit 1
    ;;
  *)
    exit 0
    ;;
esac
"""


@pytest.fixture(scope="module")
def sync_cmd() -> str:
    taskfile = yaml.safe_load(TASKFILE.read_text())
    cmds = taskfile["tasks"]["sandbox:sync"]["cmds"]
    assert len(cmds) == 1, "sandbox:sync verwacht nog maar 1 cmd-blok"
    return cmds[0].replace("{{.RIG_NAMESPACE}}", "rig-system").replace("{{.SANDBOX_KUBECTL}}", "kubectl")


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _run(sync_cmd: str, tmp_path: Path, pf_port: str) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_executable(bin_dir / "kubectl", FAKE_KUBECTL)
    _write_executable(bin_dir / "git", FAKE_GIT)

    work_dir = tmp_path / "work"
    (work_dir / "infrastructure").mkdir(parents=True)
    (work_dir / "infrastructure" / "marker.txt").write_text("sentinel\n")

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["FAKE_PF_PORT"] = pf_port
    env["FAKE_PF_MARKER"] = str(tmp_path / "pf.alive")
    env["FAKE_GIT_LOG"] = str(tmp_path / "git-push.log")

    return subprocess.run(
        ["bash", "-c", sync_cmd],
        cwd=work_dir,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


class TestNoStaticVaultToken:
    def test_the_repository_names_no_openbao_token_any_more(self) -> None:
        """OPI logs in with its own service account (RC-542), so a cluster has no token to
        set. A leftover `OPENBAO_TOKEN` anywhere is a value somebody would still fill in and
        nothing would read: a setting, a slot in the generated env-secret, or a line in a
        document that sends a reader on a handstep that no longer exists."""
        found = subprocess.run(
            ["git", "grep", "-l", "OPENBAO_TOKEN", "--", ".", ":!*/test_sandbox_vault_bootstrap_tasks.py"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )

        # OPENBAO_TOKEN_AUDIENCE and OPENBAO_TOKEN_TTL do exist: the grep is on the bare name.
        hits = [line for line in found.stdout.splitlines() if _names_the_bare_token(REPO_ROOT / line)]
        assert hits == []


def _names_the_bare_token(path: Path) -> bool:
    """Whether this file names `OPENBAO_TOKEN` itself, and not one of the settings whose
    name starts with it."""
    return bool(re.search(r"OPENBAO_TOKEN(?![_A-Z])", path.read_text()))


@pytest.fixture(scope="module")
def generation_fragment() -> str:
    """The password-generation half of `_generate-secrets-shared`, cut right after the
    final `yq` call that still writes to `$temp_file` in plaintext, before the block that
    copies it onward and encrypts it with SOPS. That lets a test read the generated value
    straight from `$temp_file` without needing an AGE key or SOPS in the test environment.
    """
    taskfile = yaml.safe_load(TASKFILE.read_text())
    cmd = taskfile["tasks"]["_generate-secrets-shared"]["cmds"][1]
    marker = "# Copy to final location and encrypt with SOPS using AGE key"
    before, found, _ = cmd.partition(marker)
    assert found, "de markeerregel is verdwenen uit de Taskfile-taak"
    return before.replace("{{.RIG_NAMESPACE}}", "rig-system").replace("{{.SANDBOX_KUBECTL}}", "kubectl")


def _run_generation(fragment: str, tmp_path: Path, *, fixed_password: str) -> str:
    """Runs the fragment against one template in `tmp_path`, with a manual `done` to close
    the `for template in ...` loop the cut reopened without closing."""
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    (templates_dir / "sample-secret.yaml").write_text(
        "apiVersion: v1\n"
        "kind: Secret\n"
        "metadata:\n"
        "  namespace: placeholder\n"
        "stringData:\n"
        '  fixed_length: "x" # @secret-gen:random:32,fixed=no\n'
        '  ordinary: "x" # @secret-gen:random:10\n'
    )
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    result_file = tmp_path / "result.yaml"

    cmd = (
        fragment.replace("{{.MODE}}", "infrastructure")
        .replace("{{.CLUSTER_NAME}}", "test")
        .replace("{{.TEMPLATES_DIR}}", str(templates_dir))
        .replace("{{.OUTPUT_DIR}}/{{.CLUSTER_FOLDER}}", str(out_dir))
        .replace("{{.FIXED_PASSWORD}}", fixed_password)
    )
    cmd += f'\ncat "$temp_file" > {result_file}\ndone\n'

    completed = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=30)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return result_file.read_text()


class TestFixedNoOverridesTheSandboxPassword:
    """RC-538: a key with a prescribed length (OpenBao's seal, a cookie secret) must never
    get the sandbox's fixed test password, which is a different length and makes the
    component refuse to start."""

    def test_a_fixed_no_field_gets_a_real_random_value(self, generation_fragment: str, tmp_path: Path) -> None:
        rendered = _run_generation(generation_fragment, tmp_path, fixed_password="admin1234")

        value = yaml.safe_load(rendered)["stringData"]["fixed_length"]
        assert value != "admin1234"
        assert len(value) == 32

    def test_an_ordinary_field_still_gets_the_fixed_password(self, generation_fragment: str, tmp_path: Path) -> None:
        rendered = _run_generation(generation_fragment, tmp_path, fixed_password="admin1234")

        assert yaml.safe_load(rendered)["stringData"]["ordinary"] == "admin1234"

    def test_without_a_fixed_password_both_fields_are_random(self, generation_fragment: str, tmp_path: Path) -> None:
        rendered = _run_generation(generation_fragment, tmp_path, fixed_password="")

        data = yaml.safe_load(rendered)["stringData"]
        assert data["fixed_length"] != "admin1234"
        assert data["ordinary"] != "admin1234"


class TestSandboxSyncPortForwardFallback:
    def test_no_hardcoded_fallback_port(self, sync_cmd: str) -> None:
        """Regression guard: a fixed local port silently forwards to whatever already owns it."""
        assert "3000:3000" not in sync_cmd
        assert re.search(r"port-forward[^\n]*:3000\b", sync_cmd), "expects the wildcard-port form"

    def test_push_reaches_the_forwarded_port_without_dying_first(self, tmp_path: Path, sync_cmd: str) -> None:
        """The port-forward must survive until after the push, not be killed right after the clone."""
        result = _run(sync_cmd, tmp_path, pf_port="34567")

        assert result.returncode == 0, result.stdout + result.stderr
        push_log = (tmp_path / "git-push.log").read_text()
        assert "origin main" in push_log

    def test_the_chosen_port_is_actually_used_for_the_retry_clone(self, tmp_path: Path, sync_cmd: str) -> None:
        """The port kubectl picked must be the one the retry clone connects to."""
        result = _run(sync_cmd, tmp_path, pf_port="45678")

        assert result.returncode == 0, result.stdout + result.stderr
        assert "localhost:45678" in result.stdout + result.stderr

    def test_the_port_forward_process_is_gone_once_the_task_ends(self, tmp_path: Path, sync_cmd: str) -> None:
        """A leaked port-forward keeps occupying a local port for every task run after this one."""
        result = _run(sync_cmd, tmp_path, pf_port="34567")
        assert result.returncode == 0, result.stdout + result.stderr

        marker = tmp_path / "pf.alive"
        deadline = time.monotonic() + 2
        while marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)

        assert not marker.exists(), "de trap moet het kill-signaal al verstuurd hebben toen bash terugkwam"
