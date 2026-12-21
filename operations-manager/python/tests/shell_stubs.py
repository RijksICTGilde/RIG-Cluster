"""Run a manifest's shell script with stubbed binaries, to measure what it does NOT do.

A guard that has to stop before any work can only be measured by proving that nothing ran:
a stub on ``$PATH`` records its own call, so an empty log is the evidence. The scripts of
``platform-backup-cronjob.yaml`` and ``platform-restore-job.yaml`` are measured this way.
"""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

#: The binaries both scripts reach for. A call to any of them is work, and work after a
#: refused configuration is what these harnesses prove absent.
PLATFORM_BACKUP_BINARIES = ("pg_dump", "pg_restore", "psql", "createdb", "dropdb", "kopia", "mc", "python3")


def stub_bin(directory: Path, log: Path, names: tuple[str, ...], *, output: str = "") -> Path:
    """A directory of stubs that append their call to ``log`` and print ``output``.

    The output goes through a file: a stub that interpolates it into its own source breaks on
    a quote, and a quote in a table name is exactly what these harnesses have to measure.
    """
    directory.mkdir(parents=True, exist_ok=True)
    stdout = directory / "stdout.txt"
    stdout.write_text(f"{output}\n")
    for name in names:
        stub = directory / name
        stub.write_text(f"#!/bin/sh\nprintf '%s\\n' \"{name} $*\" >> {log}\ncat {stdout}\n")
        stub.chmod(0o755)
    return directory


def run_script(script: str, environment: dict[str, str], tmp_path: Path, *, output: str = "") -> tuple[int, str, str]:
    """Run ``script`` with only ``environment`` set and every platform binary stubbed.

    Returns the exit code, stdout plus stderr, and the log of stub calls. The environment is
    exactly what is passed: a variable the script reads has to be in it or it is unset.
    """
    log = tmp_path / "calls.log"
    log.touch()
    bin_dir = stub_bin(tmp_path / "bin", log, PLATFORM_BACKUP_BINARIES, output=output)
    result = subprocess.run(
        ["sh", "-c", script],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"} | environment,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result.returncode, result.stdout + result.stderr, log.read_text()
