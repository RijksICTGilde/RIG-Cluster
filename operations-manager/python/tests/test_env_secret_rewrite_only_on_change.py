"""RC-533: generate-env-secrets-for-operations-manager only rewrites the env secret on a
real change.

SOPS produces different ciphertext on every run, even for identical content, so the task
used to rebuild the secret every time and left the secrets repo dirty without a real
change, and a value changed only in the SOPS file (e.g. via `sops set`) was silently
overwritten. The task now compares the decrypted content first and refuses a change made
outside the `.env` file, unless `FORCE_ENV_SECRET=true`.

The task is run by the real `task` binary, with real `sops`, `yq` and `age-keygen`: the
comparison and the staleness check are exactly the behavior a stub would mock away, and
`task` runs its shell with errexit, so a failing command there kills the whole task.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest
import yaml
from tests.programma import echt_programma

REPO_ROOT = Path(__file__).resolve().parents[3]
TASKFILE = REPO_ROOT / "Taskfile.yaml"

_needs_tools = pytest.mark.skipif(
    any(shutil.which(name) is None for name in ("age-keygen", "sops", "yq", "task")),
    reason="requires age-keygen, sops, yq and task",
)


@pytest.fixture(scope="module")
def task_shell() -> str:
    taskfile = yaml.safe_load(TASKFILE.read_text())
    (cmd,) = taskfile["tasks"]["generate-env-secrets-for-operations-manager"]["cmds"]
    return cmd


def _collating_locale() -> str | None:
    """A locale whose `sort` puts FOO_BAR before FOOBAR, unlike the byte order of yq."""
    keys = "FOOBAR\nFOO_BAR\nFOOZ\n"
    for name in ("en_US.UTF-8", "en_US.utf8"):
        proc = subprocess.run(
            ["sort"], input=keys, env={"LC_ALL": name, "PATH": "/usr/bin:/bin"}, capture_output=True, text=True
        )
        if proc.returncode == 0 and proc.stdout.startswith("FOO_BAR"):
            return name
    return None


def _tool_path() -> str:
    """PATH with the real binaries, bypassing a mise shim that does not resolve outside the repo."""
    dirs = {str(Path(echt_programma(name)).parent) for name in ("sops", "yq", "age-keygen", "task")}
    return os.pathsep.join([*dirs, "/usr/bin", "/bin"])


class _Round:
    """One env-secret round: its own AGE key, env file and output directory in tmp_path."""

    def __init__(
        self,
        tmp_path: Path,
        task_shell: str,
        secret_name: str = "operations-manager-env-secrets",  # noqa: S107 - a secret name, not a secret
    ) -> None:
        self.key_file = tmp_path / "key.txt"
        subprocess.run(["age-keygen", "-o", str(self.key_file)], capture_output=True, check=True)
        self.env_file = tmp_path / ".env.odcn-staging.secrets"
        self.output_dir = tmp_path / "out"
        self.secret_file = self.output_dir / f"{secret_name}.yaml"
        self.secret_name = secret_name
        self.namespace = "rig-staging-operations"
        self._shell = task_shell
        self._path = _tool_path()
        self._taskfile = tmp_path / "Taskfile.yaml"

    def write_env(self, **entries: str) -> None:
        self.env_file.write_text("".join(f"{k}={v}\n" for k, v in entries.items()))

    def write_env_lines(self, *lines: str) -> None:
        """For a line the keyword form cannot express, such as one without a `=`."""
        self.env_file.write_text("".join(f"{line}\n" for line in lines))

    def age_env_file(self, seconds: int = 120) -> None:
        """Push the mtime well into the past, so a later `sops set` unambiguously comes after it.

        Both timestamps have second granularity (`date +%Y-%m-%dT%H:%M:%SZ` and
        `sops.lastmodified`); without this margin a fast test run can land them in the same
        second and the staleness comparison (`>`) would wrongly not trigger.
        """
        moment = time.time() - seconds
        os.utime(self.env_file, (moment, moment))

    def run(self, *, force: str = "false", locale: str | None = None) -> subprocess.CompletedProcess[str]:
        """The one cmd of the real task, run by the real task binary with its own shell."""
        self._taskfile.write_text(
            yaml.safe_dump(
                {
                    "version": "3",
                    "tasks": {
                        "gen": {
                            "vars": {
                                "CLUSTER": "odcn-staging",
                                "ENV_FILE": str(self.env_file),
                                "KEY_FILE": str(self.key_file),
                                "OUTPUT_DIR": str(self.output_dir),
                                "SECRET_NAME": self.secret_name,
                                "NAMESPACE": self.namespace,
                                "FORCE_ENV_SECRET": force,
                            },
                            "cmds": [self._shell],
                        }
                    },
                }
            )
        )
        env = {"PATH": self._path, "HOME": str(self.output_dir.parent)}
        if locale is not None:
            env["LC_ALL"] = locale
        return subprocess.run(
            [echt_programma("task"), "--taskfile", str(self._taskfile), "--silent", "gen"],
            cwd=self.output_dir.parent,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def decrypted(self) -> str:
        private_key = self.key_file.read_text().splitlines()[2]
        proc = subprocess.run(
            ["sops", "--decrypt", str(self.secret_file)],
            env={"SOPS_AGE_KEY": private_key, "PATH": self._path},
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout


@_needs_tools
def test_first_run_creates_the_secret(tmp_path: Path, task_shell: str) -> None:
    round_ = _Round(tmp_path, task_shell)
    round_.write_env(FOO="fake-secret-1", BAZ="fake-secret-2")

    result = round_.run()

    assert result.returncode == 0, result.stderr
    assert round_.secret_file.is_file()
    assert "Added: FOO" in result.stdout
    assert "FOO: " in round_.decrypted()


@_needs_tools
def test_second_run_without_a_change_leaves_the_file_untouched(tmp_path: Path, task_shell: str) -> None:
    round_ = _Round(tmp_path, task_shell)
    round_.write_env(FOO="fake-secret-1")
    assert round_.run().returncode == 0
    before = round_.secret_file.read_bytes()

    result = round_.run()

    assert result.returncode == 0, result.stderr
    assert "env-secret ongewijzigd" in result.stdout
    assert round_.secret_file.read_bytes() == before, "identical content must not get new ciphertext"


@_needs_tools
def test_a_changed_value_rewrites_the_file_and_names_only_the_key(tmp_path: Path, task_shell: str) -> None:
    round_ = _Round(tmp_path, task_shell)
    round_.write_env(FOO="fake-secret-1", BAZ="fake-secret-2")
    assert round_.run().returncode == 0
    before = round_.secret_file.read_bytes()
    round_.write_env(FOO="fake-secret-CHANGED", BAZ="fake-secret-2")

    result = round_.run()

    assert result.returncode == 0, result.stderr
    assert "Gewijzigd: FOO" in result.stdout
    assert "Toegevoegd" not in result.stdout
    assert "Verwijderd" not in result.stdout
    assert round_.secret_file.read_bytes() != before
    assert "fake-secret-CHANGED" not in result.stdout
    assert "fake-secret-CHANGED" not in result.stderr


@_needs_tools
def test_added_and_removed_keys_are_reported_separately(tmp_path: Path, task_shell: str) -> None:
    round_ = _Round(tmp_path, task_shell)
    round_.write_env(FOO="fake-secret-1")
    assert round_.run().returncode == 0
    round_.write_env(BAZ="fake-secret-2")

    result = round_.run()

    assert result.returncode == 0, result.stderr
    assert "Toegevoegd: BAZ" in result.stdout
    assert "Verwijderd: FOO" in result.stdout


@_needs_tools
def test_a_change_made_outside_the_env_file_stops_the_task(tmp_path: Path, task_shell: str) -> None:
    round_ = _Round(tmp_path, task_shell)
    round_.write_env(FOO="fake-secret-1")
    round_.age_env_file()
    assert round_.run().returncode == 0
    private_key = round_.key_file.read_text().splitlines()[2]
    subprocess.run(
        ["sops", "set", str(round_.secret_file), '["data"]["FOO"]', '"bmVwLWJ1aXRlbi1kZS1icm9u"'],
        env={"SOPS_AGE_KEY": private_key, "PATH": _tool_path()},
        check=True,
        capture_output=True,
    )
    before = round_.secret_file.read_bytes()

    result = round_.run()

    assert result.returncode != 0
    assert "Gewijzigd: FOO" in result.stdout
    assert "buiten" in result.stdout
    assert "om gewijzigd" in result.stdout
    assert "FORCE_ENV_SECRET" in result.stdout
    assert round_.secret_file.read_bytes() == before, "a refused run must not touch the existing secret"
    assert "bmVw" not in result.stdout
    assert "bmVw" not in result.stderr


@_needs_tools
def test_force_env_secret_overwrites_the_out_of_band_change(tmp_path: Path, task_shell: str) -> None:
    round_ = _Round(tmp_path, task_shell)
    round_.write_env(FOO="fake-secret-1")
    round_.age_env_file()
    assert round_.run().returncode == 0
    private_key = round_.key_file.read_text().splitlines()[2]
    subprocess.run(
        ["sops", "set", str(round_.secret_file), '["data"]["FOO"]', '"bmVwLWJ1aXRlbi1kZS1icm9u"'],
        env={"SOPS_AGE_KEY": private_key, "PATH": _tool_path()},
        check=True,
        capture_output=True,
    )

    result = round_.run(force="true")

    assert result.returncode == 0, result.stderr
    assert "FOO: ZmFrZS1zZWNyZXQtMQ==" in round_.decrypted(), "FORCE must put the env value back"


@_needs_tools
def test_an_undecryptable_existing_secret_gets_its_own_error(tmp_path: Path, task_shell: str) -> None:
    """Without this check the comparison used to run on through an empty `old.yaml` and end
    up at the staleness message with `sops: null`, instead of at the real cause."""
    round_ = _Round(tmp_path, task_shell)
    round_.output_dir.mkdir(parents=True)
    round_.secret_file.write_text("not: encrypted\n")
    round_.write_env(FOO="fake-secret-1")

    result = round_.run()

    assert result.returncode != 0
    assert "niet te ontsleutelen" in result.stdout


@_needs_tools
def test_a_missing_env_file_still_creates_an_empty_one(tmp_path: Path, task_shell: str) -> None:
    round_ = _Round(tmp_path, task_shell)

    result = round_.run()

    assert result.returncode == 0, result.stderr
    assert round_.env_file.is_file()
    assert round_.secret_file.is_file()
    assert "Created empty secrets file" in result.stdout

    before = round_.secret_file.read_bytes()
    again = round_.run()

    assert again.returncode == 0, again.stdout + again.stderr
    assert "env-secret ongewijzigd" in again.stdout, "an empty secret must compare equal to itself"
    assert round_.secret_file.read_bytes() == before


@_needs_tools
@pytest.mark.parametrize("line", ["BAR=", "BAR"])
def test_an_empty_value_compares_equal_on_the_second_run(tmp_path: Path, task_shell: str, line: str) -> None:
    """An empty value is a bare scalar in the generated secret and `null` after the sops
    round-trip; without normalising both sides the task refuses from the second run on."""
    round_ = _Round(tmp_path, task_shell)
    round_.write_env_lines("FOO=fake-secret-1", line)
    assert round_.run().returncode == 0
    before = round_.secret_file.read_bytes()

    result = round_.run()

    assert result.returncode == 0, result.stdout + result.stderr
    assert "env-secret ongewijzigd" in result.stdout
    assert round_.secret_file.read_bytes() == before


@_needs_tools
def test_a_metadata_only_change_does_not_trip_the_staleness_guard(tmp_path: Path, task_shell: str) -> None:
    """No key differs, so nothing can have been changed outside the `.env` file: the task
    must rewrite the secret instead of refusing."""
    round_ = _Round(tmp_path, task_shell)
    round_.write_env(FOO="fake-secret-1")
    assert round_.run().returncode == 0
    round_.age_env_file()
    round_.namespace = "rig-prd-operations"

    result = round_.run()

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Alleen de metadata van de secret is gewijzigd" in result.stdout
    assert "om gewijzigd" not in result.stdout
    assert "namespace: rig-prd-operations" in round_.decrypted()


@_needs_tools
def test_keys_that_sort_differently_per_locale_still_compare(tmp_path: Path, task_shell: str) -> None:
    """`yq` sorts on bytes, `comm` on the locale collation; a mismatch makes `comm` exit 1,
    and under the errexit of the task shell that kills the task without a message."""
    locale = _collating_locale()
    if locale is None:
        pytest.skip("no locale available that collates differently from the byte order")
    round_ = _Round(tmp_path, task_shell)
    round_.write_env(FOOBAR="fake-secret-1", FOO_BAR="fake-secret-2", FOOZ="fake-secret-3")
    assert round_.run(locale=locale).returncode == 0
    round_.write_env(FOOBAR="fake-secret-CHANGED", FOO_BAR="fake-secret-2", FOOZ="fake-secret-3")

    result = round_.run(locale=locale)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Gewijzigd: FOOBAR" in result.stdout


@_needs_tools
def test_no_run_ever_shows_a_value(tmp_path: Path, task_shell: str) -> None:
    round_ = _Round(tmp_path, task_shell)
    round_.write_env(FOO="fake-secret-1")
    output = [round_.run().stdout]
    round_.write_env(FOO="fake-secret-CHANGED", BAZ="fake-secret-2")
    output.append(round_.run().stdout)
    round_.age_env_file()
    private_key = round_.key_file.read_text().splitlines()[2]
    subprocess.run(
        ["sops", "set", str(round_.secret_file), '["data"]["FOO"]', '"bmVwLWJ1aXRlbi1kZS1icm9u"'],
        env={"SOPS_AGE_KEY": private_key, "PATH": _tool_path()},
        check=True,
        capture_output=True,
    )
    output.append(round_.run().stdout)
    output.append(round_.run(force="true").stdout)

    combined = "\n".join(output)

    for value in ("fake-secret-1", "fake-secret-CHANGED", "fake-secret-2", "bmVw"):
        assert value not in combined
