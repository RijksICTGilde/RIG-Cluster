"""RC-637: sandbox:generate-env-secrets adds missing keys to an existing env secret.

Uses the real task with real sops, yq and age-keygen.
"""

from __future__ import annotations

import os
import shutil
import subprocess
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
    (cmd,) = taskfile["tasks"]["sandbox:generate-env-secrets"]["cmds"]
    return cmd


def _tool_path() -> str:
    """PATH with the real binaries, bypassing a mise shim that does not resolve outside the repo."""
    dirs = {str(Path(echt_programma(name)).parent) for name in ("sops", "yq", "age-keygen", "task")}
    return os.pathsep.join([*dirs, "/usr/bin", "/bin"])


def _generate_key(path: Path) -> None:
    subprocess.run([echt_programma("age-keygen"), "-o", str(path)], capture_output=True, check=True)
    path.chmod(0o600)


def _public_key(key_file: Path) -> str:
    return key_file.read_text().splitlines()[1].replace("# public key: ", "")


def _private_key(key_file: Path) -> str:
    return key_file.read_text().splitlines()[2]


class _Round:
    """One sandbox env-secret round: its own AGE key under ``security/`` and a tmp workdir."""

    def __init__(self, tmp_path: Path, task_shell: str) -> None:
        self.dir = tmp_path
        security = tmp_path / "security"
        security.mkdir()
        self.key_file = security / "sandbox-key.txt"
        _generate_key(self.key_file)
        self.env_file = tmp_path / ".env.sandboxed-local.secrets"
        self.output_dir = tmp_path / "out"
        self.secret_file = self.output_dir / "operations-manager-env-secrets.yaml"
        self._shell = task_shell
        self._path = _tool_path()
        self._taskfile = tmp_path / "Taskfile.yaml"

    def run(self) -> subprocess.CompletedProcess[str]:
        """The one cmd of the real task, run by the real task binary with its own shell."""
        self._taskfile.write_text(
            yaml.safe_dump(
                {
                    "version": "3",
                    "tasks": {
                        "gen": {
                            "vars": {
                                "ENV_FILE": str(self.env_file),
                                "OUTPUT_DIR": str(self.output_dir),
                                "SECRET_NAME": "operations-manager-env-secrets",
                                "NAMESPACE": "rig-system",
                            },
                            "cmds": [self._shell],
                        }
                    },
                }
            )
        )
        return subprocess.run(
            [echt_programma("task"), "--taskfile", str(self._taskfile), "--silent", "gen"],
            cwd=self.dir,
            env={"PATH": self._path, "HOME": str(self.dir)},
            capture_output=True,
            text=True,
            timeout=60,
        )

    def write_env(self, **entries: str) -> None:
        self.env_file.write_text("".join(f"{k}={v}\n" for k, v in entries.items()))

    def write_encrypted_secret(self, string_data: dict[str, str], key_file: Path | None = None) -> None:
        """Put a secret at the task's path, encrypted with ``key_file`` (default: the round key)."""
        self.output_dir.mkdir(parents=True, exist_ok=True)
        plain_file = self.dir / "plain-secret.yaml"
        plain_file.write_text(
            yaml.safe_dump(
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {"name": "operations-manager-env-secrets", "namespace": "rig-system"},
                    "type": "Opaque",
                    "stringData": dict(string_data),
                }
            )
        )
        subprocess.run(
            [
                echt_programma("sops"),
                "--encrypt",
                "--output-type",
                "yaml",
                "--age",
                _public_key(key_file or self.key_file),
                "--in-place",
                str(plain_file),
            ],
            env={"PATH": self._path, "HOME": str(self.dir)},
            capture_output=True,
            check=True,
        )
        shutil.copyfile(plain_file, self.secret_file)

    def decrypted(self) -> dict[str, object]:
        proc = subprocess.run(
            [echt_programma("sops"), "--decrypt", str(self.secret_file)],
            env={"SOPS_AGE_KEY": _private_key(self.key_file), "PATH": self._path},
            capture_output=True,
            text=True,
            check=True,
        )
        return yaml.safe_load(proc.stdout)

    def string_data(self) -> dict[str, str]:
        return self.decrypted()["stringData"]


@_needs_tools
def test_existing_secret_gets_the_missing_backup_keys_and_keeps_values(tmp_path: Path, task_shell: str) -> None:
    round_ = _Round(tmp_path, task_shell)
    original = {
        "OIDC_CLIENT_SECRET": "oidc-custom-DO-NOT-PRINT-9f3",
        "KEYCLOAK_MASTER_OIDC_CLIENT_SECRET": "sso-custom-DO-NOT-PRINT-9f3",
    }
    round_.write_encrypted_secret(original)
    round_.write_env(OIDC_CLIENT_SECRET="oidc-from-env-DO-NOT-PRINT-9f3")

    result = round_.run()

    assert result.returncode == 0, result.stdout + result.stderr
    data = round_.string_data()
    assert {"BACKUP_S3_ENDPOINT", "BACKUP_S3_ACCESS_KEY", "BACKUP_S3_SECRET_KEY"} <= data.keys()
    for key, value in original.items():
        assert data[key] == value, "an existing value must never change, even when .env differs"
    for key in ("BACKUP_S3_ENDPOINT", "BACKUP_S3_ACCESS_KEY", "BACKUP_S3_SECRET_KEY"):
        assert f"Added: {key}" in result.stdout, "the added key names are reported"
    assert "Added: OIDC_CLIENT_SECRET" not in result.stdout, "an existing key is not reported as added"


@_needs_tools
def test_an_existing_empty_value_is_not_filled_from_the_env(tmp_path: Path, task_shell: str) -> None:
    """The decision is that an existing value is never touched, even a deliberately empty one."""
    round_ = _Round(tmp_path, task_shell)
    round_.write_encrypted_secret(
        {
            "OIDC_CLIENT_SECRET": "",
            "KEYCLOAK_MASTER_OIDC_CLIENT_SECRET": "sso-custom",
        }
    )
    round_.write_env(OIDC_CLIENT_SECRET="oidc-from-env")

    result = round_.run()

    assert result.returncode == 0, result.stdout + result.stderr
    data = round_.string_data()
    assert data["OIDC_CLIENT_SECRET"] == "", "an existing empty value must not be filled from .env"
    assert "BACKUP_S3_ENDPOINT" in data


@_needs_tools
def test_a_complete_secret_is_left_byte_identical(tmp_path: Path, task_shell: str) -> None:
    round_ = _Round(tmp_path, task_shell)
    round_.write_encrypted_secret(
        {
            "OIDC_CLIENT_SECRET": "oidc-custom",
            "KEYCLOAK_MASTER_OIDC_CLIENT_SECRET": "sso-custom",
            "BACKUP_S3_ENDPOINT": "minio.example:9000",
            "BACKUP_S3_ACCESS_KEY": "backup-admin",
            "BACKUP_S3_SECRET_KEY": "backup-secret",
        }
    )
    before = round_.secret_file.read_bytes()

    result = round_.run()

    assert result.returncode == 0, result.stdout + result.stderr
    assert "env-secret is up to date" in result.stdout
    assert round_.secret_file.read_bytes() == before, "identical keys must not get new ciphertext"


@_needs_tools
def test_a_key_the_user_added_is_kept(tmp_path: Path, task_shell: str) -> None:
    round_ = _Round(tmp_path, task_shell)
    round_.write_encrypted_secret(
        {
            "OIDC_CLIENT_SECRET": "oidc-custom",
            "USER_OWN_KEY": "user-owned-DO-NOT-PRINT-9f3",
        }
    )

    result = round_.run()

    assert result.returncode == 0, result.stdout + result.stderr
    assert round_.string_data()["USER_OWN_KEY"] == "user-owned-DO-NOT-PRINT-9f3"


@_needs_tools
def test_no_run_shows_a_value(tmp_path: Path, task_shell: str) -> None:
    round_ = _Round(tmp_path, task_shell)
    round_.write_encrypted_secret(
        {
            "OIDC_CLIENT_SECRET": "oidc-custom-DO-NOT-PRINT-9f3",
            "USER_OWN_KEY": "user-owned-DO-NOT-PRINT-9f3",
        }
    )

    result = round_.run()

    combined = result.stdout + result.stderr
    assert result.returncode == 0, combined
    for value in ("oidc-custom-DO-NOT-PRINT-9f3", "user-owned-DO-NOT-PRINT-9f3"):
        assert value not in combined


@_needs_tools
def test_a_secret_encrypted_with_another_key_is_left_unchanged(tmp_path: Path, task_shell: str) -> None:
    round_ = _Round(tmp_path, task_shell)
    other_key = tmp_path / "other-key.txt"
    _generate_key(other_key)
    round_.write_encrypted_secret({"OIDC_CLIENT_SECRET": "oidc-custom"}, key_file=other_key)
    before = round_.secret_file.read_bytes()

    result = round_.run()

    assert result.returncode != 0
    assert "Cannot decrypt" in result.stdout
    assert round_.secret_file.read_bytes() == before, "a refused run must not touch the secret"


@_needs_tools
def test_a_new_file_is_created_with_the_env_overlay(tmp_path: Path, task_shell: str) -> None:
    round_ = _Round(tmp_path, task_shell)
    round_.write_env(
        KEYCLOAK_MASTER_OIDC_CLIENT_SECRET="sso-from-env",
        OIDC_CLIENT_SECRET="oidc-from-env",
    )

    result = round_.run()

    assert result.returncode == 0, result.stdout + result.stderr
    assert round_.secret_file.is_file()
    data = round_.string_data()
    assert data["KEYCLOAK_MASTER_OIDC_CLIENT_SECRET"] == "sso-from-env"
    assert data["OIDC_CLIENT_SECRET"] == "oidc-from-env"
    assert data["BACKUP_S3_ACCESS_KEY"] == "backup-admin"
