"""A failed pg_dump must never count as a successful backup.

Measured on the real script of the backup pod: the template is rendered, the shell
script is read from the pod spec and run with stubs for psql, pg_dump and kopia.
In a pipe the pod exited with kopia's status, so a pg_dump that failed produced a
snapshot of nothing and the API reported success (RC-619).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from opi.core.backup_constants import BACKUP_DUMP_FAILED_EXIT_CODE
from opi.utils.manifest_render import MANIFEST_FILTERS

if TYPE_CHECKING:
    from collections.abc import Iterator

_MANIFESTS_DIR = Path(__file__).parent.parent / "manifests"

_REFERENCE_NAME = "rc619-dump-gate"

_CTX: dict[str, object] = {
    "backup_image": "ghcr.io/minbzk/base-images/rig-backup@sha256:abc",
    "pod_name": "test-pod",
    "namespace": "rig-test",
    "service_account_name": "wies-sa",
    "timestamp": "20260520-073000",
    "backup_run_id": "20260520073000",
    "s3_endpoint": "minio.example:9000",
    "s3_bucket": "backups",
    "s3_disable_tls": True,
    "backup_prefix": "local/rig-test",
    "credentials_secret": "test-pod-credentials",
    "repository_unusable_exit_code": 21,
    "dump_failed_exit_code": BACKUP_DUMP_FAILED_EXIT_CODE,
    "kopia_hostname": "wies-production-db-appdb",
    "kopia_source": "opi-backup@wies-production-db-appdb",
    "timeout_seconds": 3600,
    "retention_keep_latest": 30,
    "retention_keep_daily": 30,
    "retention_keep_weekly": 4,
    "retention_keep_monthly": 12,
    "cluster": "local",
    "project_name": "wies",
    "deployment_name": "production",
    "component_name": "frontend",
    "db_host": "postgres.example",
    "db_port": 5432,
    "db_name": "appdb",
    "db_user": "appuser",
    "reference_name": _REFERENCE_NAME,
    "source_type": "shared",
    "generation": 1,
    "trigger": "manual",
}


def _backup_script() -> str:
    env = Environment(
        loader=FileSystemLoader(str(_MANIFESTS_DIR)),
        undefined=StrictUndefined,
        autoescape=False,
    )
    env.filters.update(MANIFEST_FILTERS)
    pod = yaml.safe_load(env.get_template("backup-database-pod.yaml.jinja").render(**_CTX))
    return pod["spec"]["containers"][0]["command"][2]


def _write_stub(bin_dir: Path, name: str, body: str) -> None:
    stub = bin_dir / name
    stub.write_text(f"#!/bin/sh\n{body}\n")
    stub.chmod(0o755)


def _run_backup_script(tmp_path: Path, pg_dump_body: str) -> tuple[int, str, Path]:
    """Run the pod script with the given pg_dump stub. Returns exit code, output, kopia log."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    kopia_log = tmp_path / "kopia.log"

    _write_stub(bin_dir, "psql", "exit 0")
    _write_stub(bin_dir, "pg_dump", pg_dump_body)
    _write_stub(
        bin_dir,
        "kopia",
        f'echo "$@" >> {kopia_log}\n'
        f'if [ "$1 $2" = "snapshot create" ]; then echo "stdin-bytes:$(($(wc -c)))" >> {kopia_log}; fi\n'
        "exit 0",
    )

    result = subprocess.run(
        ["sh", "-c", _backup_script()],
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "NAMESPACE": "rig-test",
            "REFERENCE_NAME": _REFERENCE_NAME,
            "DB_HOST": "postgres.example",
            "DB_PORT": "5432",
            "DB_NAME": "appdb",
            "DB_USER": "appuser",
            "DB_PASSWORD": "secret",
            "S3_ENDPOINT": "minio.example:9000",
            "S3_BUCKET": "backups",
            "S3_DISABLE_TLS": "true",
            "BACKUP_PREFIX": "local/rig-test",
            "KOPIA_PASSWORD": "pw",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result.returncode, result.stdout + result.stderr, kopia_log


@pytest.fixture(autouse=True)
def _remove_dump() -> Iterator[None]:
    """The pod writes its dump to /tmp, so this test leaves nothing behind there."""
    yield
    Path(f"/tmp/database-{_REFERENCE_NAME}.dump").unlink(missing_ok=True)


def test_failing_dump_creates_no_snapshot(tmp_path: Path) -> None:
    code, output, kopia_log = _run_backup_script(tmp_path, 'echo "pg_dump: error: could not read source" >&2\nexit 1')

    assert code == BACKUP_DUMP_FAILED_EXIT_CODE, output
    assert "snapshot create" not in kopia_log.read_text()


def test_empty_dump_creates_no_snapshot(tmp_path: Path) -> None:
    """pg_dump can exit 0 and leave an empty file; an empty snapshot has no content object."""
    code, output, kopia_log = _run_backup_script(
        tmp_path,
        'for arg in "$@"; do case "$arg" in --file=*) : > "${arg#--file=}" ;; esac; done\nexit 0',
    )

    assert code == BACKUP_DUMP_FAILED_EXIT_CODE, output
    assert "snapshot create" not in kopia_log.read_text()


def test_successful_dump_is_snapshotted(tmp_path: Path) -> None:
    code, output, kopia_log = _run_backup_script(
        tmp_path,
        'for arg in "$@"; do case "$arg" in --file=*) printf PGDMP > "${arg#--file=}" ;; esac; done\nexit 0',
    )

    assert code == 0, output
    log = kopia_log.read_text()
    assert "snapshot create" in log
    # The dump reaches kopia on stdin: five bytes, not an empty stream.
    assert "stdin-bytes:5" in log
