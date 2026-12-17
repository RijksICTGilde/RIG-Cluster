#!/usr/bin/env python3
"""Run pyright over ``operations-manager/python`` in batches, to cap its memory.

    python3 scripts/pyright_batches.py              # the default batch size
    python3 scripts/pyright_batches.py --batch 80   # bigger batches: faster, more memory

Needs Python 3.13 or newer for ``Path.full_match``.

Pyright holds the type information of every file it checks in one node heap, so a single
pass peaks at 1.4 GB. A batch is checked in its own process, so the peak follows the
batch size instead of the repository size.

Checking is per file: every file is in exactly one batch. The file list is this script's
own, because explicit paths on the command line override ``include``/``exclude`` from
``pyproject.toml``.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PYTHON_DIR = REPO / "operations-manager" / "python"
DEFAULT_BATCH = 40
ALWAYS_SKIPPED = ("__pycache__", "node_modules")


def is_excluded(relative: Path, patterns: list[str]) -> bool:
    """Match an ``exclude`` entry, which is a directory path or a glob with ``**``."""
    return any(relative.full_match(pattern) or relative.full_match(f"{pattern}/**") for pattern in patterns)


def source_files() -> list[Path]:
    """Every file pyright would check, relative to ``PYTHON_DIR``."""
    config = tomllib.loads((PYTHON_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    excluded = config["tool"]["pyright"]["exclude"]
    files = []
    for path in sorted(PYTHON_DIR.rglob("*.py*")):
        if path.suffix not in (".py", ".pyi"):
            continue
        relative = path.relative_to(PYTHON_DIR)
        if any(part.startswith(".") or part in ALWAYS_SKIPPED for part in relative.parts):
            continue
        if is_excluded(relative, excluded):
            continue
        files.append(relative)
    return files


def check(files: list[Path], batch: int) -> int:
    """Run pyright per batch; the exit code is the worst of the batches."""
    worst = 0
    for start in range(0, len(files), batch):
        chunk = files[start : start + batch]
        print(f"pyright {start + 1}-{start + len(chunk)} of {len(files)}", flush=True)
        result = subprocess.run(  # noqa: S603  # no shell; the argv is fixed, only the file list varies
            [sys.executable, "-m", "pyright", *(str(path) for path in chunk)],
            cwd=PYTHON_DIR,
            check=False,
        )
        worst = max(worst, result.returncode)
    return worst


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch", type=int, default=DEFAULT_BATCH, help="files per pyright process")
    arguments = parser.parse_args()

    files = source_files()
    if not files:
        print("no source files found", file=sys.stderr)
        return 1
    return check(files, arguments.batch)


if __name__ == "__main__":
    sys.exit(main())
