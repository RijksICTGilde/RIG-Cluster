"""Tests for scripts/pyright_batches.py: pyright run as capped-memory batches.

``source_files`` decides what a single ``task typecheck`` would have checked, stubs and
glob excludes included; ``check``
decides how that list is split into subprocess calls. A batch size larger than the whole
list has to behave exactly like the one existing run it replaces.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import pyright_batches  # noqa: E402


def _python_dir(tmp_path: Path, excluded: list[str]) -> Path:
    python_dir = tmp_path / "python"
    python_dir.mkdir()
    (python_dir / "pyproject.toml").write_text(f"[tool.pyright]\nexclude = {json.dumps(excluded)}\n", encoding="utf-8")
    return python_dir


def test_source_files_skips_hidden_dirs_pycache_and_configured_excludes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    python_dir = _python_dir(tmp_path, excluded=["opi/migrations", "**/generated"])
    monkeypatch.setattr(pyright_batches, "PYTHON_DIR", python_dir)

    (python_dir / "opi").mkdir()
    (python_dir / "opi" / "server.py").write_text("")
    (python_dir / "opi" / "types.pyi").write_text("")
    (python_dir / "opi" / "notes.pyc").write_text("")
    (python_dir / "opi" / "migrations").mkdir()
    (python_dir / "opi" / "migrations" / "version_1.py").write_text("")
    (python_dir / "opi" / "generated").mkdir()
    (python_dir / "opi" / "generated" / "client.py").write_text("")
    (python_dir / "__pycache__").mkdir()
    (python_dir / "__pycache__" / "cache.py").write_text("")
    (python_dir / ".venv").mkdir()
    (python_dir / ".venv" / "lib.py").write_text("")

    found = pyright_batches.source_files()

    assert found == [Path("opi/server.py"), Path("opi/types.pyi")]


def test_check_runs_one_subprocess_per_batch_and_keeps_the_worst_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    files = [Path(f"opi/module_{i}.py") for i in range(5)]
    calls: list[list[str]] = []

    def _fake_run(argv: list[str], cwd: Path, check: bool) -> object:
        calls.append(argv)
        return type("Result", (), {"returncode": 1 if len(calls) == 2 else 0})()

    monkeypatch.setattr(pyright_batches.subprocess, "run", _fake_run)

    exit_code = pyright_batches.check(files, batch=2)

    assert [len(call) - 3 for call in calls] == [2, 2, 1], "the batches follow the batch size, not the list size"
    assert exit_code == 1, "the worst batch decides the outcome"


def test_main_reports_failure_when_no_source_files_are_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pyright_batches, "source_files", list)
    monkeypatch.setattr(sys, "argv", ["pyright_batches.py"])

    assert pyright_batches.main() == 1
